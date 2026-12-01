import json
import logging

from django.conf import settings
from pydash import get
from rest_framework import serializers
from rest_framework.fields import CharField, DateField, SerializerMethodField, ChoiceField, DateTimeField, \
    BooleanField, ListField, URLField

from core.code_systems.serializers import CodeSystemConceptSerializer, TextField
from core.collections.models import Collection, CollectionReference, ExpansionParameters
from core.collections.evaluation import ExpansionEvaluation
from core.collections.parsers import CollectionReferenceParser
from core.collections.serializers import CollectionCreateOrUpdateSerializer
from core.common.constants import HEAD
from core.common.fhir_helpers import delete_empty_fields
from core.common.serializers import StatusField, IdentifierSerializer, ReadSerializerMixin
from core.fhir.serializers import CanonicalUrlField, FhirRepositorySerializerMixin, TitleField
from core.value_sets.compose import compose_errors, concept_details, modifier_errors
from core.value_sets.constants import RESOURCE_TYPE

logger = logging.getLogger('oclapi')


class FilterValueSetSerializer(ReadSerializerMixin, serializers.Serializer):
    property = CharField()
    op = ChoiceField(choices=['='])
    value = CharField()


class ValueSetConceptSerializer(CodeSystemConceptSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields.pop('definition')
        self.fields.pop('property')


class ValueSetComposeIncludeField(ReadSerializerMixin, serializers.Serializer):
    system = CharField(required=False)
    version = CharField(required=False)
    concept = ValueSetConceptSerializer(many=True, required=False)
    filter = FilterValueSetSerializer(many=True, required=False)
    valueSet = ListField(child=URLField(), required=False)

    def to_internal_value(self, data):
        # Handled by ComposeValueSetField
        pass

    def to_representation(self, instance):
        """One include or exclude: the references of one clause of a compose (ComposeValueSetField.clause_of)"""
        if not instance:
            return []
        first, include = instance[0], {}
        if first.system:
            include['system'] = IdentifierSerializer.convert_ocl_uri_to_fhir_url(first.system, 'ValueSet')
        if first.version:
            include['version'] = first.version
        concepts = [{'code': reference.code, 'display': reference.display, **(reference.concept_details or {})}
                    for reference in instance if reference.code]
        if concepts:
            include['concept'] = concepts
        if first.filter:
            include['filter'] = FilterValueSetSerializer(first.filter, many=True).data
        if first.valueset:
            include['valueSet'] = first.valueset
        return include


# a compose include's or exclude's elements OCL reads into references
INCLUDE_ELEMENTS = ('system', 'version', 'concept', 'filter', 'valueSet')


class ComposeValueSetField(serializers.Field):
    lockedDate = DateField(required=False)
    inactive = BooleanField(required=False)
    include = ValueSetComposeIncludeField()
    exclude = ValueSetComposeIncludeField(required=False)

    def to_internal_value(self, data):
        """
        Each include and exclude as written, made into references with no transform: a listed code keeps the version
        its include names, or none, so OCL's version rules pick one wherever the value set is evaluated, and keeps its
        designations and extensions (CollectionReference.concept_details). Only FHIR's elements are read
        (INCLUDE_ELEMENTS): an OCL expression's other keys, such as cascade or transform, aren't part of a FHIR
        resource. compose.inactive is the collection's own rule (Collection.include_retired). What can't be used as
        written is refused, not saved to add nothing: what compose_errors finds, and a filter OCL can't apply, as the
        API refuses it when the reference is added (Collection.get_reference_filter_errors).
        """
        errors = compose_errors(data)
        if errors:
            raise serializers.ValidationError(errors)
        references = []
        evaluation = ExpansionEvaluation()  # one default for all of them, so OCL's toggle is read once
        head = get(self.parent, 'instance.head')  # an update's filters are checked in its HEAD's namespace
        for element, include in (('include', True), ('exclude', False)):
            for index, item in enumerate(data.get(element) or []):
                expression = {key: item[key] for key in INCLUDE_ELEMENTS if key in item}
                if 'concept' in expression:  # a listed code's code and display; its details are kept apart
                    expression['concept'] = [
                        {'code': concept.get('code'), 'display': concept.get('display')}
                        for concept in expression['concept']]
                expression['include'] = include
                errors += [
                    f'compose.{element}[{index}].filter: {error}'
                    for reference_errors in Collection.get_reference_filter_errors(
                        expression, get(self.context, 'request.user'), collection=head).values()
                    for error in reference_errors['filter']]
                if not errors:
                    references += self.references_of(expression, item, evaluation)
        if errors:
            raise serializers.ValidationError(errors)
        result = {}
        if references:
            result['references'] = references
            if 'lockedDate' in data:
                result['locked_date'] = data['lockedDate']
        if 'inactive' in data:
            result['include_retired'] = data['inactive']
        return result

    @classmethod
    def references_of(cls, expression, item, evaluation):
        """An include's or exclude's references, each listed code's with its designations and extensions"""
        details = {}
        for concept in item.get('concept') or []:
            if isinstance(concept, dict):
                details.setdefault(concept.get('code'), concept_details(concept))
        references = cls.transform_to_ref(expression, evaluation)
        for reference in references:
            reference.concept_details = details.get(reference.code) if reference.code else None
        return references

    @staticmethod
    def transform_to_ref(include, evaluation=None):
        parser = CollectionReferenceParser(expression=include, evaluation=evaluation)
        parser.parse()
        parser.to_reference_structure()
        refs = parser.to_objects()
        for ref in refs:
            ref.expression = ref.build_expression()
        return refs

    @staticmethod
    def clause_of(reference):
        """
        The compose clause a reference is read back in: listed codes of one code system version share one; a filter,
        an import, or a whole code system is one of its own, so neither takes the place of the other
        """
        return (reference.include, reference.system, reference.version, tuple(reference.valueset or ()),
                json.dumps(reference.filter, sort_keys=True) if reference.filter else None, bool(reference.code))

    def to_representation(self, value):
        include = []
        exclude = []

        limit = settings.FHIR_VALUE_SET_REFERENCE_LIMIT
        references = list(value.references.filter(reference_type='concepts').order_by('id')[:limit + 1])
        self.subsetted = len(references) > limit
        grouped_references = {}
        for reference in references[:limit]:
            grouped_references.setdefault(self.clause_of(reference), []).append(reference)

        for group, ref_list in grouped_references.items():
            if group[0]:
                include.append(ValueSetComposeIncludeField(ref_list).data)
            else:
                exclude.append(ValueSetComposeIncludeField(ref_list).data)

        result = {}
        if include:
            result.update({'include': include})
        if exclude:
            result.update({'exclude': exclude})

        if result:
            result.update({'lockedDate': self.lockedDate.to_representation(value.locked_date)})
            if value.include_retired is not None:
                result['inactive'] = value.include_retired
            return result

        return None


class ValueSetDetailSerializer(FhirRepositorySerializerMixin, serializers.ModelSerializer):
    content_field = 'compose'
    left_out_before = False  # an update's HEAD's rule on retired concepts, as read for update (prepare_object)
    resourceType = SerializerMethodField(method_name='get_resource_type')
    id = CharField(source='mnemonic')
    url = CanonicalUrlField(source='canonical_url', required=False)
    title = TitleField(source='full_name', required=False)
    status = StatusField(source='*')
    meta = SerializerMethodField()
    identifier = IdentifierSerializer(many=True, required=False)
    date = DateTimeField(source='revision_date', required=False)
    compose = ComposeValueSetField(source='*', required=False)
    text = TextField(required=False)

    class Meta:
        model = Collection
        fields = ('resourceType', 'id', 'version', 'url', 'title', 'status', 'meta', 'identifier', 'date', 'contact',
                  'jurisdiction', 'name', 'description', 'publisher', 'purpose', 'copyright', 'experimental',
                  'immutable', 'text', 'compose')

    def prepare_object(self, validated_data, instance=None):
        """
        A collection as the API prepares one (CollectionCreateOrUpdateSerializer.prepare_object), with the value set's
        own rule on retired concepts when its compose gives one (compose.inactive). Given HEAD as an update reads it
        for update (update_head), it notes whether HEAD's rule left retired concepts out before.
        """
        if instance is not None and instance.is_head:
            self.left_out_before = ExpansionParameters.leaves_retired_out(instance)
        collection = CollectionCreateOrUpdateSerializer().prepare_object(validated_data, instance)
        if 'include_retired' in validated_data:
            collection.include_retired = validated_data['include_retired']
        return collection

    def create(self, validated_data):
        uri = '/'.join([self.context['request'].path.rstrip('/'), validated_data['mnemonic']])
        ident = IdentifierSerializer.include_ocl_identifier(uri, RESOURCE_TYPE, validated_data)
        collection = self.prepare_object(validated_data)
        collection_version = collection.version if collection.version != HEAD else '0.1'
        collection.version = HEAD
        collection.collection_type = 'ValueSet'

        collection.set_parent(IdentifierSerializer.get_checked_owner(self.context, ident))

        user = self.context['request'].user
        errors = Collection.persist_new(collection, user)
        if errors:
            self._errors.update(errors)
            return collection

        references = validated_data.get('references', [])
        if references:
            # atomic, so a version created meanwhile doesn't see the references without their expansion members
            with CollectionReference.atomic_when_locked():
                _, errors = collection.add_references(references, user, by_clause=True)
            if errors:
                self._errors.update(errors)
                return collection

        collection.id = None  # pylint: disable=invalid-name
        collection.version = collection_version
        collection.expansion_uri = None
        # Persist synchronously in order to return complete results in the reponse
        errors = Collection.persist_new_version(collection, user, sync=True)
        self._errors.update(errors)

        return collection

    def update(self, instance, validated_data):
        new_version = validated_data.get('version')

        if instance.active_versions.filter(version=new_version):
            self._errors.update({'version': f'Version {new_version} already exists for CodeSystem'
                                            f' {instance.mnemonic}.'})
            return instance

        collection, errors = self.update_head(instance, validated_data, self.prepare_object)
        user = self.context['request'].user

        if errors:
            self._errors.update(errors)
            return collection

        rebuild = ExpansionParameters.leaves_retired_out(collection) != self.left_out_before
        new_references = validated_data.get('references')
        if new_references is not None:  # it gives a compose: HEAD's references become what that says
            new_references, left_out = self.update_references(collection, new_references)
            if left_out:
                collection.remove_references(collection.references.filter(id__in=left_out))
                rebuild = True  # a removal takes away members kept references have too, and keeps what it excluded
        if new_references:
            with CollectionReference.atomic_when_locked():
                _, errors = collection.add_references(new_references, user, by_clause=True)
            if errors:
                self._errors.update(errors)
                return collection
        if rebuild:
            self.rebuild_expansion(collection)

        collection = self.as_new_version(collection, instance, validated_data)
        collection.expansion_uri = None
        # Persist synchronously in order to include complete results in the response
        errors = Collection.persist_new_version(collection, user, sync=True)
        self._errors.update(errors)

        return collection

    @staticmethod
    def update_references(head, references):
        """
        (references to add, ids of references to remove) to make HEAD's what an update's compose says, a clause at a
        time (CollectionReference.clause_key). One HEAD has takes the update's display, designations and extensions.
        Only references a compose can show (to concepts) are removed.
        """
        stored = {}
        for reference in head.references.filter(reference_type='concepts').order_by('id'):
            stored.setdefault(CollectionReference.clause_key(reference), []).append(reference)
        new_references, kept = [], set()
        for reference in references:
            existing = (stored.get(CollectionReference.clause_key(reference)) or [None])[0]
            if existing is None:
                new_references.append(reference)
                continue
            kept.add(existing.id)
            if (existing.display, existing.concept_details) != (reference.display, reference.concept_details):
                existing.display, existing.concept_details = reference.display, reference.concept_details
                existing.save(update_fields=['display', 'concept_details', 'updated_at'])
        return new_references, [
            reference.id for references_ in stored.values() for reference in references_ if reference.id not in kept]

    @staticmethod
    def rebuild_expansion(head):
        """
        HEAD's default expansion rebuilt with its version locks, as when its rules change (Expansion.add_references),
        after an update changed its own rule on retired concepts or took references away: its members were evaluated
        before. A member that leaves moves HEAD's export key, as any removal from an expansion does.
        """
        expansion = head.expansion if head.expansion_uri else None
        if expansion is not None:
            expansion.seed_children(index=True, force_reevaluate=True, keep_locks=True)
            expansion.update_health()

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
        return rep

    @staticmethod
    def get_resource_type(_):
        return RESOURCE_TYPE

    @staticmethod
    def get_meta(obj):
        return {'lastUpdated': obj.updated_at}

    def to_internal_value(self, data):
        """A modifier extension on the ValueSet itself changes what it means, and OCL knows none: refused"""
        errors = modifier_errors('ValueSet', data)
        if errors:
            raise serializers.ValidationError({'modifierExtension': errors})
        return super().to_internal_value(data)


class ValueSetExpansionSerializer(ValueSetDetailSerializer):
    """A value set version as $expand answers it: the read's ValueSet without compose. The view adds the expansion."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields.pop(self.content_field)
