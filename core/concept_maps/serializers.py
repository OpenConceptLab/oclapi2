import logging
from collections import OrderedDict

from rest_framework import serializers
from rest_framework.fields import CharField, SerializerMethodField, \
    DateTimeField

from core.common.fhir_helpers import delete_empty_fields
from core.concept_maps.constants import MAP_TYPE_EXTENSION, RESOURCE_TYPE, RELATIONSHIP_MAP_TYPES
from core.common.constants import HEAD
from core.common.serializers import StatusField, IdentifierSerializer, LanguageTagField
from core.fhir.adapters import r4
from core.fhir.ops.translate import concept_map_groups, relationship, written_relationship
from core.fhir.resolve import FhirResolver
from core.fhir.serializers import CanonicalUrlField, FhirRepositorySerializerMixin
from core.mappings.models import Mapping
from core.mappings.serializers import MappingDetailSerializer
from core.sources.models import Source
from core.sources.serializers import SourceCreateOrUpdateSerializer

logger = logging.getLogger('oclapi')


class ConceptMapGroupField(serializers.Field):
    """
    A ConceptMap's groups, one per source and target system, each mapping an element target, with core.fhir.ops.
    translate's systems (for the caller, at the read's base) and relationships, in R4 (equivalence), each target's map
    type as stored in OCL's map-type extension. Writes store the map type a target's extension carries, else the
    equivalence as the map type it is.
    """

    @staticmethod
    def written_map_type(target):
        """
        The map type a written target stores: the one OCL's map-type extension carries (valueString),
        exactly as written; else its equivalence as the map type it is (RELATIONSHIP_MAP_TYPES), or as written when it
        has none (relatedto). An extension that carries no map type, or one that reads as another relationship than
        the target's equivalence, is refused, so the equivalence a client reads back is the one it wrote.
        """
        equivalence = target.get('equivalence')
        extensions = target.get('extension') or []
        if not isinstance(extensions, list):
            raise serializers.ValidationError(f"The target '{target.get('code')}' has an extension that isn't a list.")
        carried = [item for item in extensions if isinstance(item, dict) and item.get('url') == MAP_TYPE_EXTENSION]
        if not carried:
            return RELATIONSHIP_MAP_TYPES.get(written_relationship(equivalence), equivalence)
        map_type = carried[0].get('valueString')
        if len(carried) > 1 or not isinstance(map_type, str) or not map_type.strip() or '\x00' in map_type:
            raise serializers.ValidationError(
                f"A target's '{MAP_TYPE_EXTENSION}' extension must be one, with the map type as valueString.")
        if equivalence and relationship(map_type) != written_relationship(equivalence):
            raise serializers.ValidationError(
                f"The map type '{map_type}' of the target '{target.get('code')}' isn't its equivalence "
                f"'{equivalence}'.")
        return map_type

    def to_internal_value(self, data):
        mappings = []
        for group in data:
            for element in group.get('element', []):
                for target in element.get('target', []):
                    mapping = {
                        'from_source_url': IdentifierSerializer.convert_fhir_url_to_ocl_uri(group.get('source'),
                                                                                            'sources'),
                        'to_source_url': IdentifierSerializer.convert_fhir_url_to_ocl_uri(group.get('target'),
                                                                                          'sources'),
                        'from_concept_code': element.get('code'),
                        'to_concept_code': target.get('code'),
                        'map_type': self.written_map_type(target)
                    }
                    mappings.append(mapping)

        return {'mappings': mappings}

    def to_representation(self, value):
        """The groups core.fhir.ops.translate.concept_map_groups makes for the caller at the read's base, in R4."""
        # TODO: support graphQL to go around the limit
        view = self.context.get('view')
        resolver = self.context.get('fhir_resolver') or FhirResolver(
            getattr(view, 'kwargs', None), getattr(self.context.get('request'), 'user', None))
        groups, self.subsetted = concept_map_groups(value, resolver)
        return r4.concept_map_groups(groups)


class ConceptMapDetailSerializer(FhirRepositorySerializerMixin, serializers.ModelSerializer):
    content_field = 'group'
    resourceType = SerializerMethodField(method_name='get_resource_type')
    id = CharField(source='mnemonic')
    url = CanonicalUrlField(source='canonical_url', required=False)
    title = CharField(source='full_name', required=False)
    status = StatusField(source='*')
    language = LanguageTagField(source='default_locale', required=False)
    meta = SerializerMethodField()
    identifier = IdentifierSerializer(many=True, required=False)
    date = DateTimeField(source='revision_date', required=False)
    group = ConceptMapGroupField(source='*', required=False)

    class Meta:
        model = Source
        fields = ('resourceType', 'url', 'title', 'status', 'id', 'language', 'meta',
                  'version', 'identifier', 'contact', 'jurisdiction', 'name', 'description', 'publisher', 'purpose',
                  'copyright', 'date', 'experimental', 'group')

    @staticmethod
    def get_resource_type(_):
        return RESOURCE_TYPE

    def to_internal_value(self, data):
        """R4's ConceptMap has one identifier (FHIR XML gives it as one), which OCL keeps as its list of identifiers."""
        if isinstance(data, dict) and isinstance(data.get('identifier'), dict):
            data = {**data, 'identifier': [data['identifier']]}
        return super().to_internal_value(data)

    @staticmethod
    def get_meta(obj):
        return {'lastUpdated': DateTimeField().to_representation(obj.updated_at)}

    def to_representation(self, instance):
        try:
            rep = super().to_representation(instance)
            delete_empty_fields(rep)
            IdentifierSerializer.include_ocl_identifier(instance.uri, RESOURCE_TYPE, rep)
            self.with_fhir_view(instance, rep)
        except (Exception, ):
            msg = f'Failed to represent "{instance.uri}" as {RESOURCE_TYPE}'
            logger.exception(msg)
            return {
                'resourceType': 'OperationOutcome',
                'issue': [{
                    'severity': 'error',
                    'details': msg
                }]
            }
        # Remove fields with 'None' value
        return OrderedDict([(key, rep[key]) for key in rep if rep[key] is not None])

    @property
    def holds_import_claim(self):
        """Whether its version's copy of HEAD keeps the source from other imports (persist_new_version)"""
        return bool(self.context.get('holds_import_claim'))

    def create(self, validated_data):
        mappings = validated_data.pop('mappings', [])
        uri = '/'.join([self.context['request'].path.rstrip('/'), validated_data['mnemonic']])
        ident = IdentifierSerializer.include_ocl_identifier(uri, RESOURCE_TYPE, validated_data)
        source = SourceCreateOrUpdateSerializer().prepare_object(validated_data)

        source.set_parent(IdentifierSerializer.get_checked_owner(self.context, ident))
        source.source_type = 'ConceptMap'

        user = self.context['request'].user
        version = source.version  # remember version if set
        if self.refuses_version_id('0.1' if version == HEAD else version):
            return source
        source.version = HEAD
        released = self.as_unreleased_head(source)
        errors = Source.persist_new(source, user)
        if errors:
            self._errors.update(errors)
            return source

        for mapping in mappings:
            mapping.update({'parent_id': source.id})
            mapping_serializer = MappingDetailSerializer(data=mapping)
            mapping_serializer.is_valid(raise_exception=True)
            Mapping.persist_new(mapping_serializer.validated_data, user)

        # Create new version
        source.version = '0.1' if version == HEAD else version
        source.released = released
        source.is_latest_version = True

        source.id = None  # pylint: disable=invalid-name
        errors = Source.persist_new_version(source, user, holds_import_claim=self.holds_import_claim)
        self._errors.update(errors)

        return source

    @staticmethod
    def is_mapping_same(first, second):
        if not isinstance(first, dict):
            first = vars(first)
        if not isinstance(second, dict):
            second = vars(second)
        return first.get('from_source_url', None) == second.get('from_source_url', None) and \
            first.get('to_source_url', None) == second.get('to_source_url', None) and \
            first.get('from_concept_code', None) == second.get('from_concept_code', None) and \
            first.get('to_concept_code', None) == second.get('to_concept_code', None) and \
            first.get('map_type', None) == second.get('map_type', None)

    def update(self, instance, validated_data):
        if self.refuses_another_id(instance, validated_data):
            return instance
        mappings = validated_data.pop('mappings', [])
        new_version = validated_data.get('version')

        if instance.active_versions.filter(version=new_version):
            self._errors.update({'version': f'Version {new_version} already exists for CodeSystem'
                                            f' {instance.mnemonic}.'})
            return instance

        if self.refuses_version_id(validated_data.get('version', instance.version)):
            return instance
        source, errors = self.update_head(instance, validated_data, SourceCreateOrUpdateSerializer().prepare_object)
        user = self.context['request'].user

        if errors:
            self._errors.update(errors)
            return source

        # Retire mapping if it does not exist in HEAD
        for mapping in source.mappings.filter(retired=False):
            found = False
            for new_mapping in mappings:
                if ConceptMapDetailSerializer.is_mapping_same(mapping, new_mapping):
                    found = True
            if not found:
                mapping.retire(user, None, 'Deleted from ConceptMap resource')

        source.refresh_from_db()

        # Add a new mapping if it does not exist in HEAD
        for new_mapping in mappings:
            found = False
            for mapping in source.mappings.filter(retired=False):
                if ConceptMapDetailSerializer.is_mapping_same(mapping, new_mapping):
                    found = True
            if not found:
                new_mapping.update({'parent_id': source.id})
                new_mapping_serializer = MappingDetailSerializer(data=new_mapping)
                new_mapping_serializer.is_valid(raise_exception=True)
                Mapping.persist_new(new_mapping_serializer.validated_data, user)

        errors = Source.persist_new_version(
            self.as_new_version(source, instance, validated_data), user, holds_import_claim=self.holds_import_claim)
        self._errors.update(errors)

        return source
