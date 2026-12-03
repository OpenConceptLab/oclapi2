import re

from django.db.models.manager import BaseManager
from django.utils.dateparse import parse_datetime
from pydash import get
from rest_framework.exceptions import PermissionDenied
from rest_framework.fields import CharField, JSONField, SerializerMethodField, FloatField, ChoiceField
from rest_framework.serializers import Serializer, Field, ValidationError, ModelSerializer, ListSerializer

from core import settings
from core.code_systems.constants import RESOURCE_TYPE as CODE_SYSTEM_RESOURCE_TYPE
from core.common.constants import INCLUDE_CONCEPTS_PARAM, INCLUDE_MAPPINGS_PARAM, LIMIT_PARAM, OFFSET_PARAM, \
    INCLUDE_VERBOSE_REFERENCES, INCLUDE_SEARCH_META_PARAM, ACCESS_TYPE_CHOICES, ACCESS_TYPE_VIEW, \
    VERIFICATION_FIELDS, VERIFICATION_HASH_REGEX, VERIFICATION_INVALID, VERIFICATION_ONLY_ON_VERSION, \
    VERIFICATION_PROCESS_REGEX, VERIFICATION_VERIFIED_AT_REGEX
from core.common.feeds import DEFAULT_LIMIT
from core.common.fhir_helpers import to_fhir_path, to_ocl_path, bcp47
from core.common.utils import to_int, get_truthy_values, normalize_public_access, cap_page_size
from core.concept_maps.constants import RESOURCE_TYPE as CONCEPT_MAP_RESOURCE_TYPE
from core.orgs.models import Organization
from core.users.models import UserProfile
from core.value_sets.constants import RESOURCE_TYPE as VALUESET_RESOURCE_TYPE


TRUTHY = get_truthy_values()


class RepoVerificationSerializerMixin:
    """Every repository write passes here, so only staff can change `verification` on any of them."""
    saved_verification_only = False

    @staticmethod
    def is_valid_verification(value):
        if not isinstance(value, dict) or set(value) != VERIFICATION_FIELDS:
            return False
        if not all(isinstance(item, str) for item in value.values()):
            return False
        if not re.fullmatch(VERIFICATION_PROCESS_REGEX, value['process']) or \
                not re.fullmatch(VERIFICATION_HASH_REGEX, value['hash']) or \
                not re.fullmatch(VERIFICATION_VERIFIED_AT_REGEX, value['verified_at']):
            return False
        try:
            return parse_datetime(value['verified_at']) is not None
        except ValueError:
            return False

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if 'verification' not in getattr(self, 'initial_data', {}):  # a nested serializer has no payload of its own
            return attrs
        value = self.initial_data['verification']
        if value == get(self.instance, 'verification'):  # a client sending back what it read changes nothing
            return attrs
        if not get(self.context, 'request.user.is_staff'):
            raise PermissionDenied()
        if not self.instance or self.instance.is_head:
            raise ValidationError({'verification': [VERIFICATION_ONLY_ON_VERSION]})
        if value is not None and not self.is_valid_verification(value):
            raise ValidationError({'verification': [VERIFICATION_INVALID]})
        attrs['verification'] = value
        return attrs

    def persist_verification_only(self, instance, validated_data):
        """A write of only the record leaves the rest of the version, and so its export, unchanged."""
        payload = getattr(self, 'initial_data', {})
        # the repository route adds an empty supported_locales to every payload
        if {key for key, value in payload.items() if value or key != 'supported_locales'} != {'verification'}:
            return False
        if 'verification' in validated_data:
            instance.verification = validated_data['verification']
            instance.save(update_fields=['verification'])
        self.saved_verification_only = True
        return True


class RootSerializer(Serializer):  # pylint: disable=abstract-method
    version = CharField()
    routes = JSONField()


class TaskSerializer(Serializer):  # pylint: disable=abstract-method
    pass


class CollectionVersionsMixin:  # pylint: disable=too-few-public-methods
    def get_collection_versions(self, obj):
        # a $cascade bundle passes its requester as `user`
        return obj.get_collection_versions(get(self, 'context.request.user') or get(self, 'context.user'))


class ReadSerializerMixin:
    """ Mixin for serializer which does not update or create resources. """

    def update(self, instance, validated_data):
        pass

    def create(self, validated_data):
        pass


class PublicAccessField(ChoiceField):
    """public_access choice that accepts the retired 'Edit' and stores it as retired_edit_as ('View' by default)."""
    def __init__(self, retired_edit_as=ACCESS_TYPE_VIEW, **kwargs):
        self.retired_edit_as = retired_edit_as
        kwargs.setdefault('choices', ACCESS_TYPE_CHOICES)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        return super().to_internal_value(normalize_public_access(data, self.retired_edit_as))


class StatusField(Field):

    def to_internal_value(self, data):
        return {'retired': data == 'retired', 'released': data == 'active'}

    def to_representation(self, value):
        if value.retired:
            return 'retired'
        if value.released:
            return 'active'
        return 'draft'


class LanguageTagField(CharField):
    """An OCL locale as a FHIR resource shows it, a BCP-47 language tag (pt_BR as pt-BR); written as it's given."""

    def to_representation(self, value):
        return bcp47(super().to_representation(value))


class IdentifierTypeCodingSerializer(ReadSerializerMixin, Serializer):
    system = CharField(default='http://hl7.org/fhir/v2/0203', required=False)
    code = CharField(default='ACSN', required=False)
    display = CharField(default='Accession ID', required=False)


class IdentifierTypeSerializer(ReadSerializerMixin, Serializer):
    text = CharField(default='Accession ID', required=False)
    coding = IdentifierTypeCodingSerializer(many=True, required=False)


class IdentifierSerializer(ReadSerializerMixin, Serializer):
    system = CharField(default=settings.API_BASE_URL, required=False)
    value = CharField(required=False)
    type = IdentifierTypeSerializer(required=False)

    @staticmethod
    def find_ocl_identifier(identifiers):
        found = None
        for ident in identifiers:
            if isinstance(ident.get('type', {}).get('coding', None), list):
                codings = ident['type']['coding']
                for coding in codings:
                    if coding.get('code', None) == 'ACSN' and \
                            coding.get('system', None) == 'http://hl7.org/fhir/v2/0203':
                        found = ident.get('value', None)
                        if found:
                            break
                if found:
                    break
        return found

    @staticmethod
    def parse_identifier(accession_id):
        id_parts = accession_id.strip().strip('/').split('/')
        if len(id_parts) < 4:
            raise ValidationError(
                'Identifier must be in a format: /{owner_type}/{owner_id}/{resourceType}/{resource_id}/, given: '
                + accession_id)

        identifier = {
            'owner_type': id_parts[0], 'owner_id': id_parts[1], 'resource_type': id_parts[2], 'resource_id': id_parts[3]
        }
        return identifier

    @staticmethod
    def convert_ocl_uri_to_fhir_url(uri, resource_type):
        """
        An OCL API relative URI (/{owner_type}/{owner_id}/{sources|collections}/{id}/...) as its repository's FHIR one
        (fhir_helpers.to_fhir_path); a ValidationError when it names no repository. Any other URI as it is.
        """
        if uri and (uri.startswith('/orgs/') or uri.startswith('/users/')):
            path = to_fhir_path(uri, resource_type)
            if path is None:
                raise ValidationError(
                    'Identifier must be in a format: /{owner_type}/{owner_id}/{resourceType}/{resource_id}/, given: '
                    + uri)
            uri = path
        return uri

    @staticmethod
    def convert_fhir_url_to_ocl_uri(uri, kind):
        """An OCL FHIR path as OCL's, its resource type's segment renamed to `kind`; any other URI as it is."""
        return to_ocl_path(uri, kind) if uri else uri

    @staticmethod
    def include_ocl_identifier(uri, resource_type, rep):
        """ Add OCL identifier if not present """
        if 'identifier' not in rep:
            rep['identifier'] = []
        ident = IdentifierSerializer.find_ocl_identifier(rep['identifier'])
        if not ident:
            ident = IdentifierSerializer.convert_ocl_uri_to_fhir_url(uri, resource_type)
            rep['identifier'].append({
                'system': settings.API_BASE_URL,
                'value': ident,
                'type': {
                    'text': 'Accession ID',
                    'coding': [{
                        'system': 'http://hl7.org/fhir/v2/0203',
                        'code': 'ACSN',
                        'display': 'Accession ID'
                    }]
                }
            })
        return IdentifierSerializer.parse_identifier(ident)

    @staticmethod
    def get_checked_owner(context, ident):
        """New repos go under the owner the request is for (URL or import owner), never one named only in the
        payload. An accession ID naming a different owner is refused."""
        owner = get(context, 'owner') or get(context, 'view.parent_resource')
        if not owner:
            raise ValidationError('Cannot find the owner to create this resource under.')
        is_org = ident['owner_type'].lower() in ['orgs', 'organization']
        if is_org != isinstance(owner, Organization) or ident['owner_id'] != owner.mnemonic:
            raise ValidationError(
                f"Accession ID owner '{ident['owner_type']}/{ident['owner_id']}' does not match "
                f"the requested owner '{owner.uri}'.")
        return owner

    @staticmethod
    def validate_identifier(value):
        accession_id = IdentifierSerializer.find_ocl_identifier(value)
        if accession_id:
            identifier = IdentifierSerializer.parse_identifier(accession_id)
            if identifier['owner_type'] not in ['users', 'orgs']:
                raise ValidationError(
                    f"Owner type='{identifier['owner_type']}' is invalid. It must be 'users' or 'orgs'")
            if identifier['resource_type'] not in [CODE_SYSTEM_RESOURCE_TYPE, VALUESET_RESOURCE_TYPE,
                                                   CONCEPT_MAP_RESOURCE_TYPE]:
                raise ValidationError(
                    f"Resource type='{identifier['resource_type']}' is invalid. "
                    f"It must be '{CODE_SYSTEM_RESOURCE_TYPE}' or '{VALUESET_RESOURCE_TYPE}' or "
                    f"'{CONCEPT_MAP_RESOURCE_TYPE}'"
                )
            if identifier['owner_type'] == 'users':
                owner_exists = UserProfile.objects.filter(username=identifier['owner_id']).exists()
            else:
                owner_exists = Organization.objects.filter(mnemonic=identifier['owner_id']).exists()
            if not owner_exists:
                raise ValidationError(
                    f"Owner of type='{identifier['owner_type']}' and id='{identifier['owner_id']}' not found.")
        else:
            raise ValidationError("OCL accession identifier is required: { "
                                              "'value': '/{owner_type}/{owner_id}/{resourceType}/{resource_id}' }, "
                                              "'type': {'coding': [{'code': 'ACSN', "
                                              "'system': 'http://hl7.org/fhir/v2/0203'}]}}")
        return value


class SearchResultSerializer(Serializer):  # pylint: disable=abstract-method
    match_type = CharField(source='_match_type', allow_null=True, allow_blank=True)
    search_score = FloatField(source='_score', allow_null=True)
    search_rerank_score = FloatField(source='_rerank_score', allow_null=True)
    search_confidence = CharField(source='_confidence', allow_null=True, allow_blank=True)
    search_highlight = SerializerMethodField()

    class Meta:
        fields = ('search_score', 'search_confidence', 'search_highlight', 'match_type', 'algorithm')

    def to_representation(self, instance):
        rep = super().to_representation(instance)

        if not rep.get('match_type', None):
            rep.pop('match_type', None)
        if not rep.get('algorithm', None):
            rep.pop('algorithm', None)

        return rep

    @staticmethod
    def get_search_highlight(obj):
        highlight = get(obj, '_highlight')
        cleaned_highlight = {}
        if highlight:
            for attr, value in highlight.items():
                cleaned_highlight[attr] = value
        return cleaned_highlight


def get_collection_in_scope(context):
    """The collection (version) a concept or mapping view is scoped to, when the view has loaded it."""
    if 'collection' in get(context, 'view.kwargs', {}):
        instance = get(context, 'request.instance')
        if get(instance, 'resource_type') == 'Collection':
            return instance
    return None


def get_requester_context(context):
    """
    The context of a concept or mapping serialized inside another serializer: the requester, whose source versions it
    names. A $cascade bundle passes its requester as `user`.
    """
    return {'user': get(context, 'request.user') or get(context, 'user')}


class RequesterVersionsMixin:
    """What a source or collection says about its repository's versions: of those the requester can view only."""
    def get_requester(self):
        return get_requester_context(self.context)['user']

    def get_previous_version_url(self, obj):
        return obj.get_previous_version_uri(self.get_requester())

    def get_latest_released_version(self, obj):
        return get(obj.get_latest_viewable_release(self.get_requester()), 'version') if (
            self.include_latest_released_version and obj.is_head) else None

    def get_versions(self, obj):
        return obj.get_viewable_versions(self.get_requester()).count()


class ExportedVersionMixin:
    """A version as its export file has it, written once for everyone who can view the version."""
    def get_previous_version_url(self, obj):  # who can view a private one can view them all
        return super().get_previous_version_url(obj) if obj.is_publicly_viewable else obj.prev_version_uri


class SourceVersionFieldMixin:
    """
    The source versions a concept or mapping is in, those the requester can view only. source_versions: their URIs.
    latest_source_version: the latest one's name or, listed in a collection, the name of the source version the row's
    references there resolved to (ocl_issues#2770).
    """
    def get_requester(self):
        return get_requester_context(self.context)['user']

    def get_source_versions(self, obj):
        return obj.get_source_versions(self.get_requester())

    def get_latest_source_version(self, obj):
        collection = get_collection_in_scope(self.context)
        if collection:
            if not hasattr(obj, '_collection_source_version'):
                obj.load_collection_source_versions([obj], collection, self.get_requester())
            return get(obj, '_collection_source_version.version')
        return obj.get_latest_source_version_name(self.get_requester())


class SourceChildPageSerializer(ListSerializer):  # pylint: disable=abstract-method
    """Serializes a page of concepts or mappings, loading the per-row lookups for the whole page first."""
    def to_representation(self, data):
        instances = list(data.all() if isinstance(data, BaseManager) else data)
        self.child.Meta.model.load_list_fields(
            instances, self.child.fields.keys(), get_collection_in_scope(self.context),
            get(self.context, 'request.user') or get(self.context, 'user'))
        preload_page = getattr(self.child, 'preload_page', None)
        if preload_page:
            preload_page(instances)
        return super().to_representation(instances)


class AbstractResourceSerializer(ModelSerializer):
    search_meta = SerializerMethodField()

    class Meta:
        abstract = True
        fields = ('search_meta',)

    def __init__(self, *args, **kwargs):  # pylint: disable=too-many-branches
        request = get(kwargs, 'context.request')
        params = get(request, 'query_params')
        self.query_params = (params or {}) if isinstance(params, dict) else (params.dict() if params else {})
        is_csv = self.query_params.get('csv', False)
        self.include_search_meta = (
                                           self.query_params.get(
                                               INCLUDE_SEARCH_META_PARAM) in TRUTHY and self.query_params.get('q')
                                   ) or is_csv or (get(request, 'path') and '/concepts/$match' in request.path)

        try:
            if not self.include_search_meta:
                self.fields.pop('search_meta', None)
            if is_csv:
                self.fields.pop('checksums', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_search_meta(self, obj):
        if self.include_search_meta:
            return SearchResultSerializer(obj).data
        return None


class AbstractRepoResourcesSerializer(AbstractResourceSerializer):
    concepts = SerializerMethodField()
    mappings = SerializerMethodField()
    references = SerializerMethodField()

    class Meta:
        abstract = True
        fields = AbstractResourceSerializer.Meta.fields + ('concepts', 'mappings', 'references')

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')

        self.query_params = {}
        self.include_concepts = False
        self.include_mappings = False
        self.include_references = False
        if params:
            self.query_params = params if isinstance(params, dict) else params.dict()
            self.include_concepts = self.query_params.get(INCLUDE_CONCEPTS_PARAM) in TRUTHY
            self.include_mappings = self.query_params.get(INCLUDE_MAPPINGS_PARAM) in TRUTHY
            self.include_references = self.query_params.get(INCLUDE_VERBOSE_REFERENCES) in TRUTHY
            self.limit = to_int(self.query_params.get(LIMIT_PARAM), DEFAULT_LIMIT)
            if self.include_concepts or self.include_mappings or self.include_references:
                self.limit = cap_page_size(self.limit)
            self.offset = to_int(self.query_params.get(OFFSET_PARAM), 0)
        try:
            if not self.include_concepts:
                self.fields.pop('concepts', None)
            if not self.include_mappings:
                self.fields.pop('mappings', None)
            if not self.include_references:
                self.fields.pop('references', None)
        except:  # pylint: disable=bare-except
            pass

        super().__init__(*args, **kwargs)

    def get_concepts(self, obj):
        results = []
        if self.include_concepts:
            from core.concepts.models import Concept
            from core.concepts.serializers import ConceptListSerializer
            queryset = self._paginate(
                Concept.apply_attribute_based_filters(obj.get_concepts_queryset(), self.query_params), '-id')
            results = self._serialize(queryset, ConceptListSerializer, get_requester_context(self.context))
        return results

    def get_mappings(self, obj):
        results = []
        if self.include_mappings:
            from core.mappings.models import Mapping
            from core.mappings.serializers import MappingListSerializer
            queryset = self._paginate(
                Mapping.apply_attribute_based_filters(obj.get_mappings_queryset(), self.query_params), '-id')
            results = self._serialize(queryset, MappingListSerializer, get_requester_context(self.context))
        return results

    def get_references(self, obj):
        results = []
        if self.include_references and obj.is_collection:
            from core.collections.serializers import CollectionReferenceSerializer
            results = self._serialize(self._paginate(obj.references, '-id'), CollectionReferenceSerializer)
        return results

    def _paginate(self, queryset, order_by='-updated_at'):
        return queryset.order_by(order_by)[self.offset:self.offset + self.limit]

    @staticmethod
    def _serialize(queryset, klass, context=None):
        return klass(queryset, many=True, context=context or {}).data
