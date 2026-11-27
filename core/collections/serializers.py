import json
from datetime import datetime

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import RegexValidator
from django.db.models import prefetch_related_objects
from django.db.models.manager import BaseManager
from pydash import get
from rest_framework.fields import CharField, ListField, IntegerField, DateTimeField, JSONField, \
    BooleanField, SerializerMethodField
from rest_framework.relations import PrimaryKeyRelatedField
from rest_framework.serializers import ModelSerializer, Serializer, ValidationError, ListSerializer

from core.client_configs.serializers import ClientConfigSerializer
from core.collections.constants import VERSION_EXPANSION_NOT_AN_OBJECT, VERSION_EXPANSION_CHOICES, \
    VERSION_EXPANSION_NONE, FORCE_SYSTEM_VERSION
from core.collections.health import ValueSetViewAccess, get_health_for, get_health_urls
from core.collections.models import Collection, CollectionReference, Expansion, ExpansionParameters
from core.common.constants import HEAD, DEFAULT_ACCESS_TYPE, NAMESPACE_REGEX, INCLUDE_SUMMARY, \
    INCLUDE_CLIENT_CONFIGS, INVALID_EXPANSION_URL, INCLUDE_STATES, INCLUDE_TASKS, INCLUDE_RESOLVED_REPO_VERSIONS, \
    INCLUDE_EXTERNAL_EXPORTS, INCLUDE_LATEST_RELEASED_VERSION, VERSION_EXPORT_EXCLUDED_FIELDS
from core.common.exceptions import Http409
from core.common.serializers import AbstractRepoResourcesSerializer, AbstractResourceSerializer, PublicAccessField, \
    RepoVerificationSerializerMixin, RequesterVersionsMixin
from core.common.utils import get_truthy_values
from core.orgs.models import Organization
from core.settings import DEFAULT_LOCALE
from core.sources.serializers import SourceVersionListSerializer
from core.users.models import UserProfile

TRUTHY = get_truthy_values()


class ValueSetAccessListSerializer(ListSerializer):  # pylint: disable=abstract-method
    """Reads which value sets the reader can view for the whole page at once, before any item is serialized"""
    def to_representation(self, data):
        items = list(data.all() if isinstance(data, BaseManager) else data)
        self.child.prime_value_set_access(items)
        return super().to_representation(items)


class ValueSetAccessMixin:
    """Health and value set versions as the reader sees them: one they can't view answers as not found"""
    @property
    def value_set_access(self):
        return ValueSetViewAccess.for_context(self.context)

    @staticmethod
    def get_stored_health(obj):
        return obj.health

    def prime_value_set_access(self, items):
        self.value_set_access.prime_urls(
            url for item in items for url in get_health_urls(self.get_stored_health(item)))

    def get_health(self, obj):
        return get_health_for(obj.health, self.value_set_access)


class ExpansionHealthSummaryMixin(ValueSetAccessMixin):
    @staticmethod
    def get_stored_health(obj):
        return getattr(obj, 'expansion_health_data', None)

    def get_expansion_health(self, obj):
        return Collection.get_expansion_health(obj, self.value_set_access)


class CollectionMinimalSerializer(AbstractResourceSerializer):
    id = CharField(source='mnemonic')
    type = CharField(source='resource_type')

    class Meta:
        model = Collection
        fields = AbstractResourceSerializer.Meta.fields + (
            'id', 'url', 'type', 'name', 'description', 'public_access')


class CollectionVersionMinimalSerializer(ModelSerializer):
    id = CharField(source='version')
    version_url = CharField(source='uri')
    type = CharField(source='resource_version_type')
    short_code = CharField(source='mnemonic')
    autoexpand = SerializerMethodField()

    class Meta:
        model = Collection
        fields = ('id', 'version_url', 'type', 'short_code', 'released', 'autoexpand', 'description', 'name', 'version')

    @staticmethod
    def get_autoexpand(obj):
        return obj.should_auto_expand


class CollectionListSerializer(RequesterVersionsMixin, AbstractResourceSerializer):
    type = CharField(source='resource_type')
    short_code = CharField(source='mnemonic')
    owner = CharField(source='parent_resource')
    owner_type = CharField(source='parent_resource_type')
    owner_url = CharField(source='parent_url')
    id = CharField(source='mnemonic')
    summary = SerializerMethodField()
    checksums = SerializerMethodField()
    latest_released_version = SerializerMethodField()
    verified = SerializerMethodField()

    class Meta:
        model = Collection
        fields = AbstractResourceSerializer.Meta.fields + (
            'short_code', 'name', 'url', 'owner', 'owner_type', 'owner_url', 'version', 'created_at', 'id',
            'collection_type', 'updated_at', 'canonical_url', 'autoexpand_head',
            'summary', 'type', 'checksums', 'latest_released_version', 'public_access', 'verified'
        )

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')

        self.query_params = {}
        if params:
            self.query_params = params if isinstance(params, dict) else params.dict()
        self.include_summary = self.query_params.get(INCLUDE_SUMMARY) in TRUTHY
        self.include_latest_released_version = self.query_params.get(INCLUDE_LATEST_RELEASED_VERSION) in TRUTHY
        try:
            if not self.include_summary:
                self.fields.pop('summary', None)
            if not self.include_latest_released_version:
                self.fields.pop('latest_released_version', None)
                self.fields.pop('verified', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_summary(self, obj):
        summary = None

        if self.include_summary:
            summary = CollectionSummarySerializer(obj, context=self.context).data

        return summary

    @staticmethod
    def get_checksums(obj):
        return obj.get_all_checksums()


    def get_verified(self, obj):
        """Whether the latest released version has a verification record; what the search index's verified flag holds"""
        return obj.is_verified if (self.include_latest_released_version and obj.is_head) else None


class CollectionVersionListSerializer(RequesterVersionsMixin, ExpansionHealthSummaryMixin, ModelSerializer):
    type = CharField(source='resource_version_type')
    short_code = CharField(source='mnemonic')
    owner = CharField(source='parent_resource')
    owner_type = CharField(source='parent_resource_type')
    owner_url = CharField(source='parent_url')
    id = CharField(source='version')
    version_url = CharField(source='uri')
    url = CharField(source='versioned_object_url')
    previous_version_url = SerializerMethodField()
    autoexpand = BooleanField(source='should_auto_expand')
    expansion_url = CharField(source='expansion_uri', read_only=True)
    checksums = SerializerMethodField()
    external_exports = SerializerMethodField()
    expansion_health = SerializerMethodField()

    class Meta:
        model = Collection
        fields = (
            'type', 'short_code', 'name', 'url', 'canonical_url', 'owner', 'owner_type', 'owner_url', 'version',
            'created_at', 'id', 'collection_type', 'updated_at', 'released', 'retired', 'version_url',
            'previous_version_url', 'autoexpand', 'expansion_url', 'checksums', 'external_exports', 'verification',
            'expansion_health'
        )
        list_serializer_class = ValueSetAccessListSerializer

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not hasattr(instance, 'expansion_health_data'):
            # only the versions list annotates it, so version lists nested elsewhere add no query per row
            data.pop('expansion_health', None)
        return data

    def get_expansion_health(self, obj):
        # only rows the versions list annotated: everywhere else the field is dropped, so no lookup per row
        return super().get_expansion_health(obj) if hasattr(obj, 'expansion_health_data') else None

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')

        self.query_params = {}
        if params:
            self.query_params = params if isinstance(params, dict) else params.dict()
        self.include_external_exports = self.query_params.get(INCLUDE_EXTERNAL_EXPORTS) in TRUTHY

        try:
            if not self.include_external_exports:
                self.fields.pop('external_exports', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    @staticmethod
    def get_checksums(obj):
        return obj.get_all_checksums()

    @staticmethod
    def get_external_exports(obj):
        from core.repos.serializers import RepoExternalExportSerializer
        queryset = obj.external_exports.filter()
        return RepoExternalExportSerializer(queryset, many=True).data


class CollectionCreateOrUpdateSerializer(RepoVerificationSerializerMixin, ModelSerializer):
    canonical_url = CharField(allow_blank=True, allow_null=True, required=False)
    public_access = PublicAccessField(required=False)

    class Meta:
        model = Collection
        lookup_field = 'mnemonic'
        validators = []
        fields = (
            '__all__'
        )

    def prepare_object(self, validated_data, instance=None):
        collection = instance if instance else Collection()
        was_head = instance is not None and instance.is_head
        collection.version = validated_data.get('version', collection.version) or HEAD
        # a stored row takes a new mnemonic only as a HEAD that stays one: a version, or a HEAD the body makes one,
        # never moves to another repository
        if instance is None or (was_head and collection.is_head):
            collection.mnemonic = validated_data.get(self.Meta.lookup_field, collection.mnemonic)
        # a stored row keeps its own access when the write sends none, a blank (private) one included
        collection.public_access = validated_data.get(
            'public_access', collection.public_access if instance else DEFAULT_ACCESS_TYPE)
        collection.default_locale = validated_data.get('default_locale', collection.default_locale or DEFAULT_LOCALE)
        supported_locales = validated_data.get('supported_locales')
        if not supported_locales:
            supported_locales = collection.supported_locales
        if supported_locales and isinstance(supported_locales, str):
            supported_locales = supported_locales.split(',')

        collection.supported_locales = supported_locales or [collection.default_locale]

        for attr in [
                'experimental', 'locked_date', 'text', 'revision_date', 'immutable', 'copyright', 'purpose',
                'jurisdiction', 'contact', 'publisher', 'identifier', 'canonical_url', 'retired', 'released',
                'organization', 'user', 'organization_id', 'user_id', 'external_id', 'extras', 'preferred_source',
                'custom_resources_linked_source', 'website', 'custom_validation_schema',
                'collection_type', 'description', 'name', 'meta',
        ]:
            setattr(collection, attr, validated_data.get(attr, get(collection, attr)))

        for attr in ['jurisdiction', 'identifier', 'contact', 'meta']:
            value = validated_data.get(attr, get(collection, attr))
            try:
                value = json.loads(value) if isinstance(value, str) else value
            except:  # pylint: disable=bare-except
                pass
            setattr(collection, attr, value)

        if instance:  # create paths pass the raw payload, so only an update may carry it
            collection.verification = validated_data.get('verification', collection.verification)

        collection.full_name = validated_data.get('full_name', collection.full_name) or collection.name
        collection.autoexpand_head = validated_data.get('autoexpand_head', collection.autoexpand_head)
        collection.autoexpand = validated_data.get('autoexpand', collection.autoexpand)
        # A new collection or version has no expansions yet, so only an update may name one.
        if collection.id:
            collection.expansion_uri = validated_data.get('expansion_uri', collection.expansion_uri)
            if collection.expansion_uri and not collection.expansions.filter(uri=collection.expansion_uri).exists():
                self._errors.update({'expansion_url': INVALID_EXPANSION_URL})

        return collection

    def update(self, instance, validated_data):
        if self.persist_verification_only(instance, validated_data):
            return instance

        original_schema = instance.custom_validation_schema
        keep_access = 'public_access' not in validated_data or instance.is_same_access(validated_data['public_access'])
        collection = self.prepare_object(validated_data, instance)
        if self._errors:
            return collection
        user = self.context['request'].user
        # an edit that sends no access, or the one it loaded (a form's), keeps the row's current access, not the one
        # read before a concurrent change
        errors = Collection.persist_changes(collection, user, original_schema, keep_access=keep_access)
        self._errors.update(errors)
        return collection


class CollectionCreateSerializer(CollectionCreateOrUpdateSerializer):
    type = CharField(source='resource_type', read_only=True)
    uuid = CharField(source='id', read_only=True)
    id = CharField(required=True, validators=[RegexValidator(regex=NAMESPACE_REGEX)], source='mnemonic')
    short_code = CharField(source='mnemonic', read_only=True)
    name = CharField(required=True)
    full_name = CharField(required=False)
    description = CharField(required=False, allow_blank=True)
    text = CharField(required=False, allow_blank=True)
    collection_type = CharField(required=False)
    custom_validation_schema = CharField(required=False, allow_blank=True, allow_null=True)
    public_access = PublicAccessField(required=False)
    default_locale = CharField(required=False, allow_blank=True)
    supported_locales = ListField(required=False, allow_empty=True)
    website = CharField(required=False, allow_blank=True)
    url = CharField(read_only=True)
    canonical_url = CharField(required=False, allow_null=True, allow_blank=True)
    custom_resources_linked_source = CharField(required=False, allow_null=True, allow_blank=True)
    preferred_source = CharField(required=False, allow_null=True, allow_blank=True)
    versions_url = CharField(read_only=True)
    concepts_url = CharField(read_only=True)
    mappings_url = CharField(read_only=True)
    owner = CharField(source='parent_resource', read_only=True)
    owner_type = CharField(source='parent_resource_type', read_only=True)
    owner_url = CharField(source='parent_url', read_only=True)
    versions = IntegerField(source='num_versions', read_only=True)
    created_on = DateTimeField(source='created_at', read_only=True)
    updated_on = DateTimeField(source='updated_at', read_only=True)
    created_by = CharField(source='owner', read_only=True)
    updated_by = CharField(read_only=True)
    extras = JSONField(required=False, allow_null=True)
    external_id = CharField(required=False, allow_blank=True)
    user_id = PrimaryKeyRelatedField(required=False, queryset=UserProfile.objects.all(), allow_null=True)
    organization_id = PrimaryKeyRelatedField(required=False, queryset=Organization.objects.all(), allow_null=True)
    version = CharField(default=HEAD)
    identifier = JSONField(required=False, allow_null=True)
    contact = JSONField(required=False, allow_null=True)
    jurisdiction = JSONField(required=False, allow_null=True)
    meta = JSONField(required=False, allow_null=True)
    publisher = CharField(required=False, allow_null=True, allow_blank=True)
    purpose = CharField(required=False, allow_null=True, allow_blank=True)
    copyright = CharField(required=False, allow_null=True, allow_blank=True)
    experimental = BooleanField(required=False, allow_null=True, default=None)
    locked_date = DateTimeField(required=False, allow_null=True)
    autoexpand_head = BooleanField(required=False, default=True)
    autoexpand = BooleanField(required=False, default=True)
    # what an expansion create takes (ExpansionSerializer), made the version's default once its references are copied
    expansion = JSONField(required=False, allow_null=True, write_only=True)

    def validate(self, attrs):
        # create/create_version consume the raw payload (not validated_data), so DRF's boolean
        # coercion never applies and a non-boolean 'released' would blow up on model save.
        # Coerce it in initial_data — the same dict the view passes to create_version.
        released = self.initial_data.get('released', None)
        if released is not None and not isinstance(released, bool):
            try:
                self.initial_data['released'] = BooleanField().to_internal_value(released)
            except ValidationError as ex:
                raise ValidationError({'released': ex.detail}) from ex
        return super().validate(attrs)

    @staticmethod
    def validate_expansion(value):
        if value is None or value in VERSION_EXPANSION_CHOICES:  # a deprecated choice, read in create_version
            return value
        if not isinstance(value, dict):
            raise ValidationError(VERSION_EXPANSION_NOT_AN_OBJECT)
        serializer = ExpansionSerializer(data=value)
        serializer.is_valid(raise_exception=True)
        return serializer

    def create(self, validated_data):
        collection = self.prepare_object(validated_data)
        user = self.context['request'].user
        errors = Collection.persist_new(collection, user)
        self._errors.update(errors)
        return collection

    @staticmethod
    def get_version_expansion_data(expansion, version, user):
        """What the version's seed makes its expansion with once its references are copied, resolved now as an
        expansion create resolves it: None for its automatic one. Deprecated choices: lock, the automatic one from
        HEAD's parameters (its default ones if HEAD has no default); latest and none, as none sent"""
        if not expansion or expansion in VERSION_EXPANSION_CHOICES:
            return version.get_legacy_expansion_data(expansion)
        return expansion.get_expansion_data(version, user)

    def create_version(self, validated_data):
        collection = self.prepare_object(validated_data)
        # the raw payload's autoexpand can be text ("false"): the version is made with its validated value
        collection.autoexpand = self.validated_data.get('autoexpand', collection.autoexpand)
        user = self.context['request'].user
        expansion = self.validated_data.get('expansion')
        if expansion == VERSION_EXPANSION_NONE:
            collection.autoexpand = False
        elif expansion:
            collection.autoexpand = True
        # Made released, it would be released before its seed builds its expansion: it's released once that's built, by
        # an update. Only a request to versions/ comes here; an import or a FHIR write builds before it answers.
        waits_for = collection.release_waits_for_expansion() if collection.released else None
        if waits_for:
            raise Http409(waits_for)
        try:
            expansion_data = self.get_version_expansion_data(expansion, collection, user)
        except ValidationError as ex:
            raise ValidationError({'expansion': ex.detail}) from ex
        errors = Collection.persist_new_version(collection, user, expansion=expansion_data)
        self._errors.update(errors)
        return collection


class ExpansionSummarySerializer(Serializer):  # pylint: disable=abstract-method
    def to_representation(self, instance):
        return instance.get_member_counts()


class CollectionSummarySerializer(RequesterVersionsMixin, ModelSerializer):
    versions = SerializerMethodField()
    expansions = IntegerField(source='expansions_count')

    class Meta:
        model = Collection
        fields = ('active_mappings', 'active_concepts', 'versions', 'active_references', 'expansions')


class CollectionSummaryDetailSerializer(CollectionSummarySerializer):
    uuid = CharField(source='id')
    id = CharField(source='mnemonic')

    class Meta:
        model = Collection
        fields = (
            *CollectionSummarySerializer.Meta.fields, 'id', 'uuid',
        )


class AbstractCollectionSummaryVerboseSerializer(ModelSerializer):
    concepts = JSONField(source='concepts_distribution')
    mappings = JSONField(source='mappings_distribution')
    versions = SerializerMethodField()
    references = JSONField(source='references_distribution')
    expansions = IntegerField(source='expansions_count')
    uuid = CharField(source='id')

    class Meta:
        model = Collection
        fields = (
            'id', 'uuid', 'concepts', 'mappings', 'versions', 'references', 'expansions',
        )

    def get_versions(self, obj):
        return obj.get_viewable_version_counts(self.context['request'].user)


class AbstractCollectionSummaryFieldDistributionSerializer(ModelSerializer):
    uuid = CharField(source='id')
    distribution = SerializerMethodField()

    class Meta:
        model = Collection
        fields = (
            'id', 'uuid', 'distribution'
        )

    def get_distribution(self, obj):
        result = {}
        fields = (get(self.context, 'request.query_params.distribution') or '').split(',')
        for field in fields:
            func = get(obj, f"get_{field}_distribution")
            if func:
                result[field] = func()
        return result


class CollectionSummaryVerboseSerializer(AbstractCollectionSummaryVerboseSerializer):
    id = CharField(source='mnemonic')


class CollectionVersionSummaryVerboseSerializer(AbstractCollectionSummaryVerboseSerializer):
    id = CharField(source='version')

    def __init__(self, *args, **kwargs):
        try:
            self.fields.pop('versions', None)
        except:  # pylint: disable=bare-except
            pass
        super().__init__(*args, **kwargs)


class CollectionSummaryFieldDistributionSerializer(AbstractCollectionSummaryFieldDistributionSerializer):
    id = CharField(source='mnemonic')


class CollectionVersionSummaryFieldDistributionSerializer(AbstractCollectionSummaryFieldDistributionSerializer):
    id = CharField(source='version')


class CollectionVersionSummarySerializer(ModelSerializer):
    expansions = IntegerField(source='expansions_count')

    class Meta:
        model = Collection
        fields = ('active_mappings', 'active_concepts', 'active_references', 'expansions')


class CollectionVersionSummaryDetailSerializer(CollectionVersionSummarySerializer):
    uuid = CharField(source='id')
    id = CharField(source='version')

    class Meta:
        model = Collection
        fields = (
            *CollectionVersionSummarySerializer.Meta.fields, 'id', 'uuid',
        )


class CollectionDetailSerializer(CollectionCreateOrUpdateSerializer, AbstractRepoResourcesSerializer):
    type = CharField(source='resource_type')
    uuid = CharField(source='id')
    id = CharField(source='mnemonic')
    short_code = CharField(source='mnemonic')
    owner = CharField(source='parent_resource')
    owner_type = CharField(source='parent_resource_type')
    owner_url = CharField(source='parent_url')
    created_on = DateTimeField(source='created_at')
    updated_on = DateTimeField(source='updated_at')
    supported_locales = ListField(required=False, allow_empty=True)
    created_by = CharField(read_only=True, source='created_by.username')
    updated_by = CharField(read_only=True, source='updated_by.username')
    summary = SerializerMethodField()
    client_configs = SerializerMethodField()
    expansion_url = CharField(source='expansion_uri', read_only=True, allow_null=True, allow_blank=True)

    class Meta:
        model = Collection
        lookup_field = 'mnemonic'
        fields = (
            'type', 'uuid', 'id', 'short_code', 'name', 'full_name', 'description', 'collection_type',
            'custom_validation_schema', 'public_access', 'default_locale', 'supported_locales', 'website',
            'url', 'owner', 'owner_type', 'owner_url',
            'created_on', 'updated_on', 'created_by', 'updated_by', 'extras', 'external_id', 'versions_url',
            'version', 'concepts_url', 'mappings_url', 'expansions_url',
            'custom_resources_linked_source', 'preferred_source',
            'canonical_url', 'identifier', 'publisher', 'contact', 'jurisdiction', 'purpose', 'copyright', 'meta',
            'immutable', 'revision_date', 'logo_url', 'summary', 'text', 'client_configs',
            'experimental', 'locked_date', 'autoexpand_head', 'expansion_url', 'checksums'
        ) + AbstractRepoResourcesSerializer.Meta.fields

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')

        self.query_params = {}
        if params:
            self.query_params = params if isinstance(params, dict) else params.dict()
        self.include_summary = self.query_params.get(INCLUDE_SUMMARY) in TRUTHY
        self.include_client_configs = self.query_params.get(INCLUDE_CLIENT_CONFIGS) in TRUTHY

        try:
            if not self.include_summary:
                self.fields.pop('summary', None)
            if not self.include_client_configs:
                self.fields.pop('client_configs', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_summary(self, obj):
        summary = None

        if self.include_summary:
            summary = CollectionSummarySerializer(obj, context=self.context).data

        return summary

    def get_client_configs(self, obj):
        if self.include_client_configs:
            return ClientConfigSerializer(obj.client_configs.filter(is_active=True), many=True).data

        return None

    def to_representation(self, instance):  # used to be to_native
        ret = super().to_representation(instance)
        ret.update({"supported_locales": instance.get_supported_locales()})
        return ret


class CollectionVersionDetailSerializer(
        RequesterVersionsMixin, ExpansionHealthSummaryMixin, CollectionCreateOrUpdateSerializer,
        AbstractRepoResourcesSerializer):
    type = CharField(source='resource_version_type')
    uuid = CharField(source='id')
    id = CharField(source='version')
    short_code = CharField(source='mnemonic')
    owner = CharField(source='parent_resource')
    owner_type = CharField(source='parent_resource_type')
    owner_url = CharField(source='parent_url')
    created_on = DateTimeField(source='created_at')
    updated_on = DateTimeField(source='updated_at')
    supported_locales = ListField(required=False, allow_empty=True)
    is_processing = BooleanField(read_only=True)
    released = BooleanField(default=False)
    version_url = CharField(source='uri')
    url = CharField(source='versioned_object_url')
    previous_version_url = SerializerMethodField()
    created_by = CharField(read_only=True, source='created_by.username')
    updated_by = CharField(read_only=True, source='updated_by.username')
    summary = SerializerMethodField()
    autoexpand = SerializerMethodField()
    expansion_url = CharField(source='expansion_uri', allow_null=True, allow_blank=True)
    states = SerializerMethodField()
    tasks = SerializerMethodField()
    external_exports = SerializerMethodField()
    expansion_health = SerializerMethodField()

    class Meta:
        model = Collection
        lookup_field = 'mnemonic'
        fields = (
            'type', 'uuid', 'id', 'short_code', 'name', 'full_name', 'description', 'collection_type',
            'custom_validation_schema', 'public_access', 'default_locale', 'supported_locales', 'website',
            'url', 'owner', 'owner_type', 'owner_url', 'version_url', 'previous_version_url',
            'created_on', 'updated_on', 'created_by', 'updated_by', 'extras', 'external_id', 'version',
            'version', 'concepts_url', 'mappings_url', 'expansions_url', 'is_processing', 'released', 'retired',
            'canonical_url', 'identifier', 'publisher', 'contact', 'jurisdiction', 'purpose', 'copyright', 'meta',
            'immutable', 'revision_date', 'summary', 'text', 'experimental', 'locked_date',
            'autoexpand', 'expansion_url', 'checksums', 'states', 'tasks', 'external_exports', 'verification',
            'expansion_health'
        ) + AbstractRepoResourcesSerializer.Meta.fields
        read_only_fields = ('verification',)
        list_serializer_class = ValueSetAccessListSerializer

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')
        self.include_summary = False
        self.include_states = False
        self.include_tasks = False
        if params:
            self.query_params = params.dict()
            self.include_summary = self.query_params.get(INCLUDE_SUMMARY) in TRUTHY
            self.include_states = self.query_params.get(INCLUDE_STATES) in TRUTHY
            self.include_tasks = self.query_params.get(INCLUDE_TASKS) in TRUTHY
            self.include_external_exports = self.query_params.get(INCLUDE_EXTERNAL_EXPORTS) in TRUTHY

        try:
            if not self.include_summary:
                self.fields.pop('summary', None)
            if not self.include_states:
                self.fields.pop('states', None)
            if not self.include_tasks:
                self.fields.pop('tasks', None)
            if not self.include_external_exports:
                self.fields.pop('external_exports', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_summary(self, obj):
        summary = None

        if self.include_summary:
            summary = CollectionVersionSummarySerializer(obj).data

        return summary

    def get_states(self, obj):
        states = None

        if self.include_states:
            states = obj.states

        return states

    def get_tasks(self, obj):
        tasks = None

        if self.include_tasks:
            tasks = obj.get_tasks_info()

        return tasks

    @staticmethod
    def get_autoexpand(obj):
        return obj.should_auto_expand

    @staticmethod
    def get_external_exports(obj):
        from core.repos.serializers import RepoExternalExportSerializer
        queryset = obj.external_exports.filter()
        return RepoExternalExportSerializer(queryset, many=True).data


class CollectionReferenceSerializer(ModelSerializer):
    reference_type = CharField(read_only=True)
    uuid = CharField(source='id', read_only=True)
    type = CharField(source='resource_type', read_only=True)
    resolved_repo_versions = SerializerMethodField()

    class Meta:
        model = CollectionReference
        fields = (
            'expression', 'reference_type', 'id', 'last_resolved_at', 'uri', 'uuid', 'include', 'type',
            'resolved_repo_versions'
        )

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')
        self.include_resolved_repo_versions = False
        self.resolved_system_version_cache = {}
        self.resolved_valueset_version_cache = {}
        self.expansion_cache = {}
        if params:
            self.query_params = params.dict()
            self.include_resolved_repo_versions = self.query_params.get(INCLUDE_RESOLVED_REPO_VERSIONS) in TRUTHY

        super().__init__(*args, **kwargs)

        try:
            if not self.include_resolved_repo_versions:
                self.fields.pop('resolved_repo_versions', None)
        except:  # pylint: disable=bare-except
            pass

    def get_resolved_repo_versions(self, obj):
        """Return request-scoped memoized repository versions when explicitly requested."""
        if not self.include_resolved_repo_versions:
            return None
        return obj.get_resolved_repo_versions_serialized(
            self.resolved_system_version_cache, self.resolved_valueset_version_cache, self.expansion_cache,
            get(self, 'context.request.user')
        )


class CollectionReferenceDetailSerializer(CollectionReferenceSerializer):
    concepts = IntegerField(source='concepts_count', read_only=True)
    mappings = IntegerField(source='mappings_count', read_only=True)
    created_by = DateTimeField(source='created_by.username', read_only=True)

    class Meta:
        model = CollectionReference
        fields = (
            *CollectionReferenceSerializer.Meta.fields,
            'code', 'resource_version', 'namespace', 'system', 'version', 'valueset', 'cascade', 'filter', 'display',
            'created_at', 'updated_at', 'concepts', 'mappings', 'translation', 'transform',
            'created_by'
        )


class CollectionVersionExportSerializer(CollectionVersionDetailSerializer):
    collection = JSONField(source='snapshot')
    # a file is a finished snapshot, though the export's own task is still tracked while it writes
    is_processing = SerializerMethodField()

    class Meta:
        model = Collection
        fields = (
            *(field for field in CollectionVersionDetailSerializer.Meta.fields
              if field not in VERSION_EXPORT_EXCLUDED_FIELDS),
            'collection'
        )

    @staticmethod
    def get_is_processing(_):
        return False


class ExpansionParametersValidationMixin:
    """What an expansion create is given: parameters, or parameters_from (HEAD, or a version's or an expansion's URL)
    with any parameters overriding them"""
    def validate(self, attrs):
        attrs = super().validate(attrs)
        if 'parameters' not in attrs and not attrs.get('parameters_from'):
            raise ValidationError({'parameters': [self.fields['parameters'].error_messages['required']]})
        return attrs

    @staticmethod
    def validate_extras(value):
        """An object, or none"""
        if value is not None and not isinstance(value, dict):
            raise ValidationError('Must be an object.')
        return value

    @staticmethod
    def validate_parameters(value):
        """Keys lose their spaces, as they are read; a key no expansion applies or stores is rejected"""
        if value and not isinstance(value, dict):
            raise ValidationError('Must be an object of expansion parameters.')
        value = ExpansionParameters.normalize_keys(value)
        unsupported = ExpansionParameters.get_unsupported_keys(value)
        if unsupported:
            message = f"Not a supported expansion parameter. Use one of: {', '.join(ExpansionParameters.SUPPORTED)}."
            raise ValidationError({key: [message] for key in unsupported})
        return value

    def get_expansion_data(self, version, user):
        """What the version's new expansion is made with (Collection.cascade_children_to_expansion), by an expansion
        create or a version create alike: these validated data, parameters_from resolved now, and the parameters
        checked as they'll be stored. A ValidationError, answered 400, if they can't be"""
        data = dict(self.validated_data)
        parameters_from = data.pop('parameters_from', None)
        try:
            version.check_expansion_mnemonic(data.get('mnemonic'))
            data['parameters'] = version.resolve_expansion_parameters(data.get('parameters'), parameters_from)
        except DjangoValidationError as ex:
            raise ValidationError(ex.message_dict) from ex
        errors = self.get_version_parameter_errors(
            data.get('parameters'), Expansion.get_system_version_namespace(version.owner_url))
        if errors:
            raise ValidationError({'parameters': errors})
        return {**data, 'created_by_id': user.id, 'updated_by_id': user.id}

    @staticmethod
    def get_version_parameter_errors(parameters, namespace):
        """{parameter: errors} for each version parameter (ExpansionParameters.VERSION_PINS) that isn't a list of
        readable url|version entries, or, as FHIR's $expand reads system-version and force-system-version, that names
        more than one version of a source"""
        errors = {}
        for key in ExpansionParameters.VERSION_PINS:
            value = get(parameters, key)
            if value is None or value == '':
                continue
            if not isinstance(value, str):
                errors[key] = [
                    'Must be a comma-separated string of canonical URLs (url|version) or repository version URLs.']
                continue
            unreadable = Expansion.get_unreadable_system_version_entries(value)
            if unreadable:
                errors[key] = [
                    f"Cannot read {entry}. Use at most one | (write a | in a version as %7C) and no NUL character."
                    for entry in unreadable
                ]
            elif key in (ExpansionParameters.INCLUDE_SYSTEM, FORCE_SYSTEM_VERSION):
                conflicts = Expansion.get_system_version_conflicts(value, namespace)
                if conflicts:
                    errors[key] = [
                        f"Names more than one version of {repo_url}: {', '.join(entries)}. "
                        f"Use only one version of a source in {key}."
                        for repo_url, entries in conflicts.items()
                    ]
        return errors


class ExpansionReaderParametersMixin:
    """parameters as the reader may see them (Expansion.get_parameters_for); what's sent in is read as given"""
    def to_representation(self, instance):
        data = super().to_representation(instance)
        if 'parameters' in data:
            data['parameters'] = instance.get_parameters_for(self.value_set_access)
        return data


class ExpansionSerializer(
        ExpansionReaderParametersMixin, ExpansionParametersValidationMixin, ValueSetAccessMixin, ModelSerializer):
    summary = SerializerMethodField()
    url = CharField(source='uri', read_only=True)
    parameters = JSONField(required=False)
    # HEAD, or the URL of a version (its default expansion) or an expansion of the same collection
    parameters_from = CharField(required=False, write_only=True)
    collection_version = CharField(read_only=True, source='collection_version_name')
    health = SerializerMethodField()

    class Meta:
        model = Expansion
        fields = (
            'mnemonic', 'id', 'parameters', 'parameters_from', 'canonical_url', 'url', 'summary', 'is_processing',
            'collection_version', 'extras', 'health', 'health_is_current', 'built_with', 'build_failed_at'
        )
        read_only_fields = ('health_is_current', 'built_with', 'build_failed_at')
        list_serializer_class = ValueSetAccessListSerializer

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')
        self.include_summary = False
        if params:
            self.query_params = params.dict()
            self.include_summary = self.query_params.get(INCLUDE_SUMMARY) in TRUTHY

        try:
            if not self.include_summary:
                self.fields.pop('summary', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_summary(self, obj):
        summary = None

        if self.include_summary:
            summary = ExpansionSummarySerializer(obj).data

        return summary


class ExpansionDetailSerializer(
        ExpansionReaderParametersMixin, ExpansionParametersValidationMixin, ValueSetAccessMixin, ModelSerializer):
    COLLECTION_VERSION_RELATIONS = ('explicit_collection_versions', 'evaluated_collection_versions')
    summary = SerializerMethodField()
    url = CharField(source='uri', read_only=True)
    parameters = JSONField(required=False)
    parameters_from = CharField(required=False, write_only=True)
    created_on = DateTimeField(source='created_at', read_only=True)
    created_by = DateTimeField(source='created_by.username', read_only=True)
    explicit_collection_versions = SerializerMethodField()
    explicit_source_versions = SerializerMethodField()
    evaluated_collection_versions = SerializerMethodField()
    evaluated_source_versions = SerializerMethodField()
    collection_version = CharField(read_only=True, source='collection_version_name')
    unresolved_repo_versions = SerializerMethodField()
    health = SerializerMethodField()

    class Meta:
        model = Expansion
        fields = (
            'mnemonic', 'id', 'parameters', 'parameters_from', 'canonical_url', 'url', 'summary', 'created_on',
            'created_by',
            'is_processing', 'unresolved_repo_versions', 'collection_version',
            'explicit_collection_versions', 'explicit_source_versions',
            'evaluated_collection_versions', 'evaluated_source_versions', 'extras', 'health', 'health_is_current',
            'built_with', 'build_failed_at'
        )
        read_only_fields = ('health_is_current', 'built_with', 'build_failed_at')
        list_serializer_class = ValueSetAccessListSerializer

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')
        self.include_summary = False
        if params:
            self.query_params = params.dict()
            self.include_summary = self.query_params.get(INCLUDE_SUMMARY) in TRUTHY

        try:
            if not self.include_summary:
                self.fields.pop('summary', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_unresolved_repo_versions(self, obj):
        return obj.get_unresolved_repo_versions_for(get(self.context, 'request.user'))

    def prime_value_set_access(self, items):
        super().prime_value_set_access(items)
        prefetch_related_objects(items, *self.COLLECTION_VERSION_RELATIONS)
        self.value_set_access.prime_versions([
            version for item in items for relation in self.COLLECTION_VERSION_RELATIONS
            for version in getattr(item, relation).all()])

    def get_viewable_collection_versions(self, versions):
        access = self.value_set_access
        versions = list(versions)
        access.prime_versions(versions)
        # built without the request, as the nested lists always were: no external exports per row
        return CollectionVersionListSerializer(
            [version for version in versions if access.can_view(version)], many=True, context={'user': access.user}
        ).data

    def get_explicit_collection_versions(self, obj):
        return self.get_viewable_collection_versions(obj.explicit_collection_versions.all())

    def get_evaluated_collection_versions(self, obj):
        return self.get_viewable_collection_versions(obj.evaluated_collection_versions.all())

    def get_viewable_source_versions(self, obj, relation):
        versions = obj.get_viewable_source_versions(relation, self.value_set_access.user)
        return SourceVersionListSerializer(versions, many=True, context=self.context).data

    def get_explicit_source_versions(self, obj):
        return self.get_viewable_source_versions(obj, 'explicit_source_versions')

    def get_evaluated_source_versions(self, obj):
        return self.get_viewable_source_versions(obj, 'evaluated_source_versions')

    def get_summary(self, obj):
        summary = None

        if self.include_summary:
            summary = ExpansionSummarySerializer(obj).data

        return summary


class ReferenceExpressionResolveSerializer(Serializer):  # pylint: disable=abstract-method
    reference_type = SerializerMethodField()
    resolved = SerializerMethodField()
    timestamp = SerializerMethodField()

    class Meta:
        fields = (
            'reference_type', 'resolved', 'timestamp'
        )

    @staticmethod
    def get_reference_type(obj):
        return 'canonical' if get(obj, 'is_fqdn') else 'relative'

    @staticmethod
    def get_resolved(obj):
        return bool(obj.id)

    @staticmethod
    def get_timestamp(_):
        return datetime.now()
