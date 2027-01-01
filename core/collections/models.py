import copy
import json
import logging
from collections import Counter
from functools import reduce
from operator import or_
import threading
import time
from contextlib import nullcontext

from celery.states import SUCCESS, FAILURE, REVOKED, REJECTED
from dirtyfields import DirtyFieldsMixin
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError, PermissionDenied, ObjectDoesNotExist
from django.db import models, transaction, connection
from django.db.models import UniqueConstraint, F, QuerySet, Max, Min, Exists, OuterRef
from django.db.models.functions import Coalesce, Lower, Upper
from django.db.models.lookups import In
from django.utils import timezone
from django.utils.functional import cached_property
from elasticsearch_dsl import Q
from pydash import get, compact, find

from core.collections.constants import (
    VERSION_TOO_LONG, READD_RESERVED_ATTEMPTS, EXPANSION_IS_PROCESSING, VERSION_IS_EXPORTING,
    COLLECTION_TYPE, REFERENCE_ALREADY_EXISTS, CONCEPT_FULLY_SPECIFIED_NAME_UNIQUE_PER_COLLECTION_AND_LOCALE,
    CONCEPT_PREFERRED_NAME_UNIQUE_PER_COLLECTION_AND_LOCALE, COLLECTION_VERSION_TYPE,
    REFERENCE_TYPE_CHOICES, CONCEPT_REFERENCE_TYPE, MAPPING_REFERENCE_TYPE, SOURCE_MAPPINGS, SOURCE_TO_CONCEPTS,
    TRANSFORM_TO_RESOURCE_VERSIONS, COLLECTION_REFERENCE_TYPE, TRANSFORM_TO_EXTENSIONAL,
    RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE, UNRESOLVED_RESOURCE_VERSION_TYPE,
    INTENSIONAL_REFERENCE_RESOURCE_VERSIONS_TOGGLE, EXPANSION_LOCKED_REPO_VERSION_TOGGLE, VERSION_EXPANSION_LOCK,
    VERSION_EXPANSION_LATEST, REFERENCE_FOUND_NOTHING, REFERENCE_VERSION_NOT_HELD, REFERENCE_EXCLUDED_BY_PARAMETERS,
    REFERENCE_VALUESET_NOT_FOUND, REFERENCE_VALUESET_NOT_EXPANDED, REFERENCE_NOT_SAVED_VALUESET_NOT_FOUND_FMT,
    REFERENCE_NOT_SAVED_VALUESET_NOT_EXPANDED_FMT, REFERENCE_FILTER_NOT_APPLIED, UNRESOLVED_FILTER_TYPE,
    EXPANSION_HEALTH_TOGGLE, EXPANSION_HEALTH_DEBOUNCE_SECONDS, HEALTH_RELEVANT_VERSION_FIELDS,
    VERSION_CHECK_FAILED_TYPE, REFERENCE_VALUESET_LOOP, REFERENCE_NOT_SAVED_VALUESET_LOOP_FMT, UNRESOLVED_ENTRY_IDS,
    UNRESOLVED_REPOSITORY_NOT_FOUND_MARK,
    REFERENCE_SEARCH_OPTIONS_TOGGLE, SYSTEM_VERSION, FORCE_SYSTEM_VERSION, CHECK_SYSTEM_VERSION,
    DEFAULT_VALUESET_VERSION, PARAMETERS, VERSIONS_MATCH, WILDCARD_SYSTEM_VERSION,
    MEMBERSHIP_BATCH_SIZE, PROPAGATED_TYPES,
    RELEASE_WAITS_FOR_EXPANSION, RELEASE_WAITS_FOR_REBUILD, EXPANSION_MNEMONIC_TAKEN, EXPANSION_WAIT_TIMED_OUT,
    EXPANSION_MNEMONIC_RESERVED, EXPANSION_BUILD_QUEUED_IN_TRANSACTION_TOGGLE,
    EXPANSION_PARAMETERS_FROM_HEAD_WITHOUT_DEFAULT, EXPANSION_PARAMETERS_FROM_VERSION_WITHOUT_DEFAULT,
    EXPANSION_PARAMETERS_FROM_NOT_FOUND, EXPANSION_PARAMETERS_FROM_PROCESSING, EXPANSION_PARAMETERS_FROM_FAILED)
from core.collections.evaluation import ExpansionEvaluation, CodeReferenceBatch
from core.collections import filters as database_filters
from core.collections.reserved_members import ReservedMembers, can_hold, may_hold
from core.sources.supplements import concepts_of as supplement_concepts_of, spellings
from core.collections.health import SYSTEM_VERSION_PARAMETER_TYPE, get_health_for, may_know_deleted_version
from core.collections.parsers import CollectionReferenceParser
from core.collections.translators import CollectionReferenceTranslator
from core.collections.utils import is_concept, is_mapping
from core.common.checksums import VersionCompareMixin, ChecksumDiff
from core.common.constants import (
    ES_REQUEST_TIMEOUT, ES_REQUEST_TIMEOUT_ASYNC, HEAD, ALL, EXCLUDE_WILDCARD_SEARCH_PARAM, EXCLUDE_FUZZY_SEARCH_PARAM,
    SEARCH_MAP_CODES_PARAM, INCLUDE_SEARCH_META_PARAM, VERBOSE_PARAM, NAMESPACE_INVALID_CHAR_REGEX, LIMIT_PARAM,
    OFFSET_PARAM, FACETS_ONLY, BRIEF_PARAM, RAW_PARAM, INCLUDE_RETIRED_PARAM, INCLUDE_MAPPINGS_PARAM,
    INCLUDE_INVERSE_MAPPINGS_PARAM, INCLUDE_EXTRAS_PARAM,
    CONSECUTIVE_HYPHENS_REGEX)
from core.common.es import ESScript
from core.common.exceptions import Http409
from core.common.models import ConceptContainerModel, BaseResourceModel
from core.common.search import CustomESSearch
from core.common.tasks import seed_children_to_expansion, batch_index_resources, index_expansion_concepts, \
    index_expansion_mappings, readd_references_to_expansion_on_references_removal, compute_expansion_health, \
    refresh_reference_results, job_lock, collection_version_compare
from core.common.utils import drop_version, to_owner_uri, generate_temp_version, es_id_in, \
    get_resource_class_from_resource_name, to_snake_case, \
    es_to_pks, id_batches, split_list_by_condition, decode_string, is_canonical_uri, encode_string, \
    get_truthy_values, get_falsy_values, get_current_authorized_user, to_camel_case, to_parent_kwargs_from_uri, \
    is_versioned_uri, split_canonical, to_parent_uri, is_unreadable_canonical, chunks
from core.common.utils import is_version_wildcard, version_matches, newest_version, fhir_spelling, holdable, \
    to_database_upper
from core.concepts.constants import LOCALES_FULLY_SPECIFIED
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT
from core.concepts.models import Concept
from core.mappings.models import Mapping
from core.orgs.constants import ORG_OBJECT_TYPE
from core.tasks.constants import SEED_EXPANSION_TASK_NAME
from core.tasks.models import Task
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.users.constants import USER_OBJECT_TYPE

TRUTHY = get_truthy_values()
FALSEY = get_falsy_values()
logger = logging.getLogger('oclapi')


class Collection(DirtyFieldsMixin, VersionCompareMixin, ConceptContainerModel):
    OBJECT_TYPE = COLLECTION_TYPE
    OBJECT_VERSION_TYPE = COLLECTION_VERSION_TYPE
    COMPARES_BY_SOURCE = True
    # set by add_references: get_added_pairs, for the response
    added_pairs = None

    es_fields = {
        'collection_type': {'sortable': True, 'filterable': True, 'facet': True, 'exact': True},
        'mnemonic': {'sortable': False, 'filterable': True, 'exact': True},
        '_mnemonic': {'sortable': True, 'filterable': False, 'exact': False},
        'name': {'sortable': False, 'filterable': True, 'exact': True},
        '_name': {'sortable': True, 'filterable': False, 'exact': False},
        'last_update': {'sortable': True, 'filterable': False, 'default': 'desc'},
        'updated_by': {'sortable': False, 'filterable': False, 'facet': True},
        'locale': {'sortable': False, 'filterable': True, 'facet': True},
        'owner': {'sortable': True, 'filterable': True, 'facet': True, 'exact': True},
        'owner_type': {'sortable': False, 'filterable': True, 'facet': True},
        'custom_validation_schema': {'sortable': False, 'filterable': True, 'facet': True},
        'canonical_url': {'sortable': False, 'filterable': True, 'exact': True},
        'experimental': {'sortable': False, 'filterable': False, 'facet': False},
        'external_id': {'sortable': False, 'filterable': True, 'facet': False, 'exact': True},
        'retired': {'sortable': False, 'filterable': True, 'facet': True},
        'verified': {'sortable': False, 'filterable': True, 'facet': True},
    }

    class Meta:
        db_table = 'collections'
        constraints = [
            UniqueConstraint(
                fields=['mnemonic', 'version', 'organization'],
                name="org_collection_unique",
                condition=models.Q(user=None),
            ),
            UniqueConstraint(
                fields=['mnemonic', 'version', 'user'],
                name="user_collection_unique",
                condition=models.Q(organization=None),
            )
        ]
        indexes = [
                      models.Index(fields=['uri']),
                      models.Index(name="coll_mnemonic_like", fields=["mnemonic"], opclasses=["text_pattern_ops"]),
                      models.Index(fields=['public_access']),
                      models.Index(
                          name='coll_org_released',
                          fields=['mnemonic', 'organization', '-created_at'],
                          condition=(models.Q(user__isnull=True, is_active=True, released=True))
                      ),
                      models.Index(
                          name='coll_user_released',
                          fields=['mnemonic', 'user', '-created_at'],
                          condition=(models.Q(organization__isnull=True, is_active=True, released=True))
                      ),
                  ] + ConceptContainerModel.Meta.indexes

    collection_type = models.TextField(blank=True)
    preferred_source = models.TextField(blank=True)
    custom_resources_linked_source = models.TextField(blank=True)
    immutable = models.BooleanField(null=True, blank=True, default=None)
    locked_date = models.DateTimeField(null=True, blank=True)
    # whether its members include retired concepts (FHIR's compose.inactive): False leaves them out wherever it's
    # evaluated, whatever an expansion's activeOnly says (ExpansionParameters); None or True keeps OCL's default
    include_retired = models.BooleanField(null=True, blank=True, default=None)
    # the code system supplements it declares (url or url|version), applied wherever it's evaluated under FHIR's rules
    # (ExpansionEvaluation.supplements_for): FHIR's valueset-supplement extension. Not in the API's serializers yet
    declared_supplements = ArrayField(models.TextField(), default=list, null=True, blank=True)
    autoexpand_head = models.BooleanField(default=True, null=True)
    autoexpand = models.BooleanField(default=True, null=True)
    expansion_uri = models.TextField(null=True, blank=True)

    def set_active_concepts(self):
        expansion = self.expansion
        if expansion:
            self.active_concepts = expansion.concepts.filter(retired=False, is_active=True).count()

    def set_active_mappings(self):
        expansion = self.expansion
        if expansion:
            self.active_mappings = expansion.mappings.filter(retired=False, is_active=True).count()

    @staticmethod
    def get_search_document():
        from core.collections.documents import CollectionDocument
        return CollectionDocument

    @classmethod
    def get_base_queryset(cls, params):
        collection = params.pop('collection', None)
        contains_uri = params.pop('contains', None)
        include_references = params.pop('include_references', None) in TRUTHY
        queryset = super().get_base_queryset(params)
        if collection:
            queryset = queryset.filter(cls.get_exact_or_criteria('mnemonic', collection))
        if contains_uri:
            # public versions whose HEAD is public too, as anyone may ask which collections hold an expression
            queryset = queryset.filter(cls.get_viewable_versions_criteria(None), references__expression=contains_uri)
        if include_references:
            queryset = queryset.prefetch_related('references')

        return queryset

    @property
    def collection(self):
        return self.mnemonic

    @staticmethod
    def get_resource_url_kwarg():
        return 'collection'

    def update_version_data(self, head):
        super().update_version_data(head)
        self.collection_type = head.collection_type
        self.preferred_source = head.preferred_source
        self.custom_resources_linked_source = head.custom_resources_linked_source
        self.immutable = head.immutable
        self.locked_date = head.locked_date
        self.include_retired = head.include_retired
        self.declared_supplements = list(head.declared_supplements or [])

    @property
    def should_auto_expand(self):
        if self.is_head:
            return self.autoexpand_head

        return self.autoexpand

    def save(
            self, *args, force_insert=False, force_update=False, using=None, update_fields=None
    ):
        is_new = not self.id
        dirty_fields = self.get_dirty_fields()
        # as stored: an instance of another version saved over this row (a FHIR ValueSet update) isn't a switch
        switches_expansion = self.id and dirty_fields.get('expansion_uri') and (
            update_fields is None or 'expansion_uri' in update_fields) and Collection.objects.filter(
            id=self.id).exclude(expansion_uri=self.expansion_uri).exists()
        if switches_expansion:
            self.last_child_removal_at = timezone.now()  # another expansion may not list all of this one's members
            self.__dict__.pop('version_export_path', None)
            if update_fields is not None:
                update_fields = [*update_fields, 'last_child_removal_at']

        super().save(*args, force_insert=force_insert, force_update=force_update, using=using,
                     update_fields=update_fields)

        if self.id and 'canonical_url' in dirty_fields:
            self.resolve_url_registry_entries_later()
        if self.id and not is_new and HEALTH_RELEVANT_VERSION_FIELDS & set(dirty_fields):
            Expansion.mark_health_not_current_for_repository(self)
        if self.id and not is_new and 'expansion_uri' in dirty_fields:
            Expansion.on_default_expansion_change(self, dirty_fields['expansion_uri'])

    def post_create_actions(self):
        if self.should_auto_expand:
            self.cascade_children_to_expansion(index=False)

    def post_default_expansion_switch(self):
        self.update_children_counts()
        Expansion.queue_reference_results_refresh(self.id)

    def validate(self, reference, by_clause=False):
        """by_clause: a reference already there with its expression is the same one only if it's the same clause too
        (CollectionReference.clause_key), as add_references(by_clause=True) keeps them apart"""
        max_length = CollectionReference._meta.get_field('version').max_length  # pylint: disable=protected-access
        if len(reference.version or '') > max_length:  # checked here too: without auto-expand nothing else would
            return {reference.expression: {'errors': [{'description': VERSION_TOO_LONG.format(max_length)}]}}
        if self.should_auto_expand:
            reference.full_clean()
        else:
            reference.last_resolved_at = None
        errors = {}

        if reference.expression:
            same_refs = self.references.filter(expression=reference.expression, include=reference.include)
            if by_clause:
                same_refs = same_refs.filter(valueset=reference.valueset) if reference.valueset else same_refs.filter(
                    models.Q(valueset__isnull=True) | models.Q(valueset=[]))
            if same_refs.exists():
                errors = {
                    reference.expression: {
                        'errors': [{
                            'description': REFERENCE_ALREADY_EXISTS,
                            'conflicting_references': [ref.uri for ref in same_refs]
                        }]
                    }
                }
                return errors

        if self.is_openmrs_schema and self.expansion_uri:
            if reference._concepts is None or reference._concepts.count() == 0:  # pylint: disable=protected-access
                return None
            for concept in reference._concepts:   # pylint: disable=protected-access
                errors1 = self.check_concept_uniqueness_in_collection_and_locale_by_name_attribute(
                    concept, attribute='type__in', value=LOCALES_FULLY_SPECIFIED,
                    error_message=CONCEPT_FULLY_SPECIFIED_NAME_UNIQUE_PER_COLLECTION_AND_LOCALE
                ) or []
                errors2 = self.check_concept_uniqueness_in_collection_and_locale_by_name_attribute(
                    concept, attribute='locale_preferred', value=True,
                    error_message=CONCEPT_PREFERRED_NAME_UNIQUE_PER_COLLECTION_AND_LOCALE
                ) or []
                if errors1 or errors2:
                    errors[concept.uri] = {'errors': [*errors1, *errors2]}
        return errors

    def check_concept_uniqueness_in_collection_and_locale_by_name_attribute(
            self, concept, attribute, value, error_message
    ):
        other_concepts_in_collection = self.expansion.concepts
        if not other_concepts_in_collection.exists():
            return False

        errors = []
        matching_names_in_concept = {}
        for name in concept.active_names.filter(**{attribute: value}).order_by('-id'):
            name_key = f"{name.name}_{name.locale}"
            if name_key in matching_names_in_concept:
                errors.append(self.__get_conflicting_concept_error(concept, name, error_message))
            matching_names_in_concept[name_key] = True
            other = other_concepts_in_collection.filter(
                names__name=name.name, names__locale=name.locale, **{f"names__{attribute}": value})
            if other.exclude(versioned_object_id=concept.versioned_object_id).exists():
                for other_concept in other:
                    conflicting_concept_name = other_concept.active_names.filter(
                        name=name.name, locale=name.locale, **{attribute: value}).first()
                    if conflicting_concept_name:
                        errors.append(
                            self.__get_conflicting_concept_error(
                                other_concept, conflicting_concept_name, error_message))
        return errors or False

    def __get_conflicting_concept_error(self, concept, name, error_message):
        return {
            'description': error_message,
            'conflicting_concept_url': concept.uri,
            'conflicting_concept_id': concept.mnemonic,
            'conflicting_concept_name': concept.display_name,
            'conflicting_name_url': f"{concept.uri}names/{name.id}/",
            'conflicting_name': name.name,
            'conflicting_references': [ref.uri for ref in concept.collection_references(self)]
        }

    @transaction.atomic
    def add_expressions(
            self, data, user, cascade=False, transform=False, _async=False):
        references = self.parse_expressions(data, user, cascade, transform, collection=self)
        return self.add_references(references, user, _async)

    @staticmethod
    def parse_expressions(data, user, cascade=False, transform=False, collection=None):  # pylint: disable=too-many-arguments
        parser = CollectionReferenceParser(data, transform, cascade, user, collection)
        parser.parse()
        parser.to_reference_structure()
        references = parser.to_objects()
        return references

    def get_unapplied_valueset_message(self, reference):
        reason = reference.unapplied_valuesets[0][1]
        message_format = REFERENCE_NOT_SAVED_VALUESET_NOT_EXPANDED_FMT \
            if reason == REFERENCE_VALUESET_NOT_EXPANDED else REFERENCE_NOT_SAVED_VALUESET_NOT_FOUND_FMT
        return message_format.format(
            self.name, ', '.join(valueset for valueset, _reason in reference.unapplied_valuesets if _reason == reason))

    @staticmethod
    def get_reference_filter_errors(data, user=None, cascade=False, transform=False, collection=None):  # pylint: disable=too-many-arguments
        """{expression: {'filter': [why]}} for each reference to add to the collection whose filter names a property
        or op it can't apply. Nothing is saved; under FHIR's rules, a reference's source is resolved, as the
        collection would resolve it, to read the properties it declares"""
        parser = CollectionReferenceParser(data, transform, cascade, user)
        parser.parse()
        errors = {}
        for structure in parser.to_reference_structure():
            reference = CollectionReference(
                **{**structure, 'valueset': parser.get_formatted_valueset(structure.get('valueset'))}).default_to(
                    parser.evaluation)
            if collection is not None:
                reference.collection = collection
            filter_errors = reference.get_filter_errors()
            if filter_errors:
                errors[reference.expression or reference.build_expression()] = {'filter': filter_errors}
        return errors

    def get_import_loop_errors(self, reference):
        """
        Under FHIR's rules (OCL's toggle decides for the API), a reference with a value set whose evaluation leads back
        to this collection version, directly or through others, isn't saved (ValueSetImports): [why], else
        None. Its value sets resolve as this version's default expansion would evaluate it.
        """
        if not reference.valueset:
            return None
        evaluation = ExpansionEvaluation()
        if not evaluation.fhir_rules:
            return None
        expansion = self.expansion if self.expansion_uri else None
        imports = ValueSetImports(evaluation, self, expansion.parameters if expansion else {})
        locks = list(expansion.evaluated_collection_versions.filter(is_active=True).order_by('-id')) if (
            expansion and expansion.built_with) else None
        reference.set_evaluation(evaluation)
        reference.set_valueset_locks(locks, imports.rules.value_set_versions if imports.rules else None)
        try:
            looping = [
                valueset for valueset, version in reference.resolved_valuesets
                if version.id in reference.viewable_valueset_version_ids and imports.leads_to(version, self.id)]
        finally:
            reference.set_valueset_locks(None)
            reference.set_evaluation(None)
        if not looping:
            return None
        return [REFERENCE_NOT_SAVED_VALUESET_LOOP_FMT.format(self.name, ', '.join(looping))]

    def add_references(self, references, user=None, _async=False, by_clause=False):  # pylint: disable=too-many-locals
        """by_clause: references that differ only in including or excluding, or in the value sets they intersect with,
        are kept apart, not deduplicated by their expression, which doesn't say either (a FHIR compose's clauses)"""
        errors = {}
        unapplied_errors = {}
        added_references = []
        total_references = []
        is_locked = CollectionReference.is_expansion_locked_repo_version_on()
        for reference in references:
            reference.expression = reference.build_expression()
            # before generating, so cascade-and-transform resolves in this collection's namespace and locks
            reference.collection = self
            if is_locked:
                reference._async = _async  # pylint: disable=protected-access
            reference.clear_resolution_cache()
            generated = reference.generate_references()
            if not generated and reference.unapplied_valuesets:
                # a cascade-and-transform reference whose value set can't be applied generates nothing: say why
                unapplied_errors[reference.expression] = [self.get_unapplied_valueset_message(reference)]
            total_references += generated
        total_references = CollectionReference.dedupe_by_expression(total_references, by_clause)
        for reference in total_references:
            reference.collection = self
            reference.created_by = user
            reference._async = _async  # pylint: disable=protected-access
            try:
                reference_errors = self.validate(reference, by_clause) or self.get_import_loop_errors(reference)
                if not reference_errors:
                    reference.save()
            except Exception as ex:
                reference_errors = ex.messages if hasattr(ex, 'messages') else str(ex)
            if reference_errors:
                errors[reference.expression] = reference.add_errors = reference_errors
                continue
            if reference.id:
                added_references.append(reference)
        # a direct include of the same expression in this request answers for it instead
        added_expressions = {reference.expression for reference in added_references if reference.include}
        errors = {
            **{expression: error for expression, error in unapplied_errors.items()
               if expression not in added_expressions}, **errors}

        if self.expansion_uri and added_references:  # one that saved none changes nothing it doesn't select
            expansion = self.expansion
            expansion.add_references(added_references)
            expansion.mark_health_out_of_date()
        if added_references:
            Expansion.mark_health_not_current_for_value_set(self)
        self.__dict__.pop('locked_source_versions', None)
        self.__dict__.pop('locked_collection_versions', None)
        if user and user.is_authenticated:
            self.updated_by = user
        fields = ['updated_by', 'updated_at']
        if added_references:  # an added member can be older than the others, or than a removal, so it marks the key
            self.last_child_removal_at = timezone.now()
            self.__dict__.pop('version_export_path', None)
            fields.append('last_child_removal_at')
        # only who changed it: its other values were saved by the caller, and a concurrent write's stay (its access)
        self.save(update_fields=fields)
        self.update_children_counts()
        self.added_pairs = self.get_added_pairs(total_references, unapplied_errors)
        return added_references, errors

    @staticmethod
    def get_added_pairs(references, unapplied_errors):
        """[address, what refused its inclusion, what refused its exclusion] for each address a request both
        included and excluded, for its response"""
        # an inclusion refused while its cascade was generated counts too, unless a direct one answers for it
        included = {
            **unapplied_errors, **{
                reference.expression: reference.add_errors
                for reference in references if reference.include is True
            }
        }
        return [
            [reference.expression, included[reference.expression], reference.add_errors]
            for reference in references if reference.include is False and reference.expression in included
        ]

    def get_added_pair_items(self):
        """An item for each side of added_pairs, as the references response answers it: `exclude` says which,
        and a refused side's `message` says why"""
        return [
            {
                'added': not error, 'expression': expression, 'exclude': not include,
                **({'message': error} if error else {})
            }
            for expression, include_error, exclude_error in self.added_pairs or []
            for include, error in ((True, include_error), (False, exclude_error))
        ]

    def seed_references(self):
        """HEAD's references, copied once and whole: a rerun of its seed finds them already here"""
        head = self.head
        if not head or self.references.exists():
            return
        with transaction.atomic():  # all or none, so a seed stopped partway leaves none for its rerun to trust
            for reference in head.references.order_by('id'):
                # copied, not resolved here: a reference HEAD never resolved stays unresolved
                new_reference = reference.clone(last_resolved_at=reference.last_resolved_at, collection=self)
                new_reference.save()
                new_reference.concepts.set(reference.concepts.all())
                new_reference.mappings.set(reference.mappings.all())

    @staticmethod
    def is_validation_necessary():
        return False

    @property
    def expansions_count(self):
        return self.expansions.count()

    @staticmethod
    def get_expansions_concepts_queryset(expansions, params):
        """The concepts in any of `expansions`, from whichever source, filtered by a concept list's `params`."""
        concept_ids = Expansion.concepts.through.objects.filter(expansion__in=expansions).values('concept_id')
        return Concept.get_base_queryset({**params, 'collection': None, 'version': None}).filter(id__in=concept_ids)

    def delete(self, using=None, keep_parents=False, force=False, sync=False):
        """
        The concepts and mappings in a deleted version's expansions (every version's, when HEAD is deleted) keep its
        name and URLs in their search documents until they're indexed again (OpenConceptLab/ocl_online#740). Once the
        delete commits, they are.
        """
        version_ids = list(self.versions.values_list('id', flat=True)) if self.is_head else [self.id]
        expansions = {'expansion__collection_version_id__in': version_ids}
        concept_ids = set(Expansion.concepts.through.objects.filter(**expansions).values_list('concept_id', flat=True))
        mapping_ids = set(Expansion.mappings.through.objects.filter(**expansions).values_list('mapping_id', flat=True))
        user = get(self, 'head.updated_by') or self.updated_by  # HEAD's last editor, as Source.delete's
        try:
            super().delete(using=using, keep_parents=keep_parents, force=force, sync=sync)
        finally:  # the rows may be gone even if a later step (export cleanup) failed; a rollback drops this
            transaction.on_commit(
                lambda: self.queue_children_reindex(concept_ids, mapping_ids, user), robust=True)

    def delete_references(self, expressions):
        if expressions == ALL:  # Deprecated: Old way
            # one transaction, so no one sees the expansion emptied while the references remain
            with CollectionReference.atomic_when_locked():
                expansion = self.expansion if self.expansion_uri else None
                if expansion:
                    expansion.delete_expressions(expressions)
                if self.references.all().delete()[0]:
                    self.mark_own_child_removal()
                if expansion:
                    expansion.drop_unresolved_entries_of_deleted_references()
                    expansion.mark_health_out_of_date()
                Expansion.mark_health_not_current_for_value_set(self)
            self.update_children_counts()
            return

        self.remove_references(self.references.filter(expression__in=expressions))

    def remove_references(self, references, readd=True):
        """Members and references go in one transaction, so no one sees one gone without the other. readd=False: a
        rebuild of its expansion follows, so nothing is added again (Expansion.delete_references)"""
        with CollectionReference.atomic_when_locked():
            expansion = self.expansion if self.expansion_uri else None
            if expansion:
                expansion.delete_references(references, readd=readd)
            is_removed = bool(references.delete()[0])
            if is_removed:  # an export lists references too, even one that has no members
                self.mark_own_child_removal()
            if expansion:
                expansion.drop_unresolved_entries_of_deleted_references()
                expansion.mark_health_out_of_date()
            Expansion.mark_health_not_current_for_value_set(self)
        if is_removed:
            self.update_children_counts()

    def get_cascaded_mapping_uris_from_concept_expressions(self, expressions):
        mapping_uris = []

        if not self.expansion_uri:
            return mapping_uris

        for expression in expressions:
            if is_concept(expression):
                mapping_uris += list(
                    self.expansion.mappings.filter(
                        from_concept__uri__icontains=drop_version(expression)).values_list('uri', flat=True)
                )

        return mapping_uris

    def cascade_children_to_expansion(self, expansion_data=None, index=True, sync=False):  # pylint: disable=arguments-differ
        # none from its own seed, or one it marks automatic: its automatic expansion, the one name a request can't take
        expansion_data = dict(expansion_data) if expansion_data else None
        is_automatic = expansion_data is None or bool(expansion_data.pop('automatic', False))
        if not expansion_data:
            expansion_data = {}
        should_auto_expand = self.should_auto_expand

        if is_automatic and should_auto_expand:
            expansion_data['auto_mnemonic'] = Expansion.get_auto_expand_mnemonic(self.version)
            # a release's is evaluated with its parameters, not read from the results its references were copied with,
            # whatever the lock toggle
            expansion_data['force_reevaluate'] = not self.is_head
        else:
            self.check_expansion_mnemonic(get(expansion_data, 'mnemonic'))
        if 'created_by_id' not in expansion_data:
            expansion_data['created_by_id'] = self.created_by_id
            expansion_data['updated_by_id'] = self.created_by_id
        # the first made on a version with no default (an automatic one only if it autoexpands) becomes it; the seed's
        # automatic one also replaces a default not to keep, as a build that was never published
        may_be_default = should_auto_expand or not is_automatic
        replaces = self.expansion_uri if is_automatic and should_auto_expand and self.expansion_uri and \
            self.has_default_to_replace() else None
        claims = may_be_default and (not self.expansion_uri or bool(replaces))
        claim_default = claims and CollectionReference.is_expansion_locked_repo_version_on()
        expansion = Expansion.persist(
            index=index, collection_version=self, sync=sync, claim_default=claim_default,
            replaces_default=replaces if claim_default else None, **expansion_data)

        # only its default: a whole-row save would undo an edit made to the version while its references were copied
        if claim_default:
            self.refresh_from_db(fields=['expansion_uri'])
            if self.expansion_uri == expansion.uri:
                self.save(update_fields=['expansion_uri'])
                self.forget_changelog()
        elif claims:
            self.expansion_uri = expansion.uri
            self.save(update_fields=['expansion_uri'])
            self.forget_changelog()
            # a seed that ended before this made it the default stored no health
            if Expansion.objects.filter(id=expansion.id, is_processing=False, health_is_current__isnull=True).exists():
                # the seed saved what it found (unresolved repositories among it) on its own copy
                expansion.refresh_from_db()
                expansion.update_health()

        return expansion

    @property
    def compares_now(self):
        """Whether its seed queues its changelog: not while its default expansion is being built, as its members would
        read as removed and a release keeps what was read. The build queues it once it's ended (queue_changelog)"""
        return self.is_head or not self.expansion_uri or not Expansion.objects.filter(
            uri=self.expansion_uri, collection_version_id=self.id, is_processing=True).exists()

    def forget_changelog(self, compares=False):
        """Its default expansion changed, or was built again: the changelogs and checksum map read from what it held
        before are dropped. If there were any (or `compares`), its changelog is compared again, now, or by the
        default's build once it ends (compares_now). One read later is compared again then (run_diff)"""
        if self.is_head:
            return
        from core.repos.models import VersionChangelog, VersionChecksumMap
        changelogs = VersionChangelog.objects.filter(models.Q(version1_url=self.url) | models.Q(version2_url=self.url))
        checksum_maps = VersionChecksumMap.objects.filter(version_url=self.url)
        compares = compares or changelogs.exists() or checksum_maps.exists()
        changelogs.delete()
        checksum_maps.delete()
        if compares and self.compares_now:
            self.queue_changelog()

    def queue_changelog(self):
        """Its changelog against the version before it, if there's one"""
        prev_version = None if self.is_head else self.prev_version
        if not prev_version:
            return
        Task.queue_on_commit(
            collection_version_compare, (prev_version.uri, self.uri, True, 4, 'json', True), user=self.updated_by,
            persist_args=True)

    def has_default_to_replace(self):
        """No default, or one not to keep: a build maybe never queued, or an automatic expansion not to reuse. A
        request-made default that can stand is kept"""
        default = self.expansion
        return not default or default.is_build_abandoned or (
            default.is_auto_generated and not default.is_reusable_as_automatic)

    def check_expansion_mnemonic(self, mnemonic):
        """A request can't name an expansion as this version's automatic one"""
        auto_mnemonic = Expansion.get_auto_expand_mnemonic(self.version)
        if mnemonic == auto_mnemonic:
            raise ValidationError({'mnemonic': [EXPANSION_MNEMONIC_RESERVED.format(auto_mnemonic)]})

    @property
    def owner_url(self):
        """Its owner's URL: an unsaved version, with no URI yet, takes it from HEAD"""
        return self.parent_url if self.uri else get(self, 'head.parent_url')

    def check_parameters_from(self, parameters_from):
        """The expansion parameters_from names in this collection: HEAD's default expansion, a version's default (by its
        URL), or an expansion (by its URL). A ValidationError (400) if there's none or its last build failed, Http409
        while it's being built"""
        if not parameters_from:
            return None
        head = self.head
        url = parameters_from if parameters_from == HEAD or parameters_from.endswith('/') else parameters_from + '/'
        expansion, version = None, None
        if url in (HEAD, head.uri, f'{head.uri}{HEAD}/'):
            version = head
        else:
            versions = head.active_versions
            expansion = Expansion.objects.filter(uri=url, collection_version__in=versions).first()
            version = None if expansion else versions.filter(uri=url).first()
        if version:
            expansion = version.expansion if version.expansion_uri else None
            if not expansion:
                message = EXPANSION_PARAMETERS_FROM_HEAD_WITHOUT_DEFAULT if version.is_head else \
                    EXPANSION_PARAMETERS_FROM_VERSION_WITHOUT_DEFAULT.format(version.uri)
                raise ValidationError({'parameters_from': [message]})
        if not expansion:
            raise ValidationError({'parameters_from': [EXPANSION_PARAMETERS_FROM_NOT_FOUND]})
        if expansion.is_processing:
            raise Http409(EXPANSION_PARAMETERS_FROM_PROCESSING.format(expansion.uri))
        if expansion.build_failed_at:
            raise ValidationError({'parameters_from': [EXPANSION_PARAMETERS_FROM_FAILED.format(expansion.uri)]})
        return expansion

    def resolve_expansion_parameters(self, parameters, parameters_from=None):
        """An expansion create's parameters. With parameters_from: those that recreate the expansion it names
        (Expansion.get_parameters_to_recreate), resolved now, without keys no longer accepted, and any given overriding
        them: a version parameter entry by entry, by the code system or value set each names"""
        source = self.check_parameters_from(parameters_from)
        if not source:
            return parameters
        inherited = source.get_parameters_to_recreate()
        unsupported = ExpansionParameters.get_unsupported_keys(inherited)
        given = ExpansionParameters.normalize_keys(parameters or {})
        merged = {**{key: value for key, value in inherited.items() if key not in unsupported}, **given}
        namespace = Expansion.get_system_version_namespace(self.owner_url)
        for key in ExpansionParameters.ENTRY_MERGED:
            if key in given and key in inherited:
                merged[key] = ExpansionParameters.merge_entries(key, inherited[key], given[key], namespace)
        return merged

    def get_legacy_expansion_data(self, choice):
        """What a deprecated version create choice asks for (a request's, or one older code queued): lock, the
        automatic expansion with HEAD's parameters resolved now when HEAD has a default; latest, none and lock without
        one, the automatic expansion as none sent"""
        head_expansion = get(self.head, 'expansion') if choice == VERSION_EXPANSION_LOCK else None
        if head_expansion:
            return {'parameters': head_expansion.get_parameters_to_recreate(), 'automatic': True}
        return None

    def lock_for_new_expansion(self):
        """Holds its row until the transaction ends, so its expansions are made one at a time. An update, not a lock
        alone: a REPEATABLE READ transaction that waited on it then fails to serialize, and its retry sees new rows"""
        Collection.objects.filter(id=self.id).update(expansion_uri=F('expansion_uri'))

    @property
    def expansion(self):
        if self.expansion_uri:
            return self.expansions.filter(uri=self.expansion_uri).first()

        return None

    def release_waits_for_expansion(self, expansion_uri=None):
        """
        Why releasing it waits for its default expansion, or None: a version is released only once that's built. A
        version being made waits when it will build one. A saved one waits while its default expansion (its own, or the
        one expansion_uri names, which it's being given; '' for none) is processing, or until it's rebuilt when its last
        build failed, or with none, while it expands itself and its seed, which makes that expansion, is still running
        """
        if not self.id:
            return RELEASE_WAITS_FOR_EXPANSION if self.should_auto_expand else None
        if expansion_uri is None:
            expansion_uri = self.expansion_uri
        if expansion_uri:
            # every expansion with its URL, in one read; the first is the one read as its default, and rebuilt
            states = list(self.expansions.filter(uri=expansion_uri).order_by('id').values_list(
                'is_processing', 'build_failed_at'))
            if any(is_processing for is_processing, _ in states):  # a rebuild too, until it ends
                return RELEASE_WAITS_FOR_EXPANSION
            return RELEASE_WAITS_FOR_REBUILD if states and states[0][1] else None
        # is_processing leaves only the tasks still running, among which an export builds no expansion
        if self.should_auto_expand and self.is_processing and Task.objects.filter(
                id__in=self._background_process_ids, name__iendswith='seed_children_to_new_version').exists():
            return RELEASE_WAITS_FOR_EXPANSION
        return None

    def wait_until_exportable(self):
        """
        Waits until its default expansion, which its export lists, is built. False when that build failed: its members
        may be partial, so they aren't exported until a re-evaluation succeeds
        """
        expansion = self.expansion
        if expansion:
            expansion.wait_until_processed()
            return not expansion.build_failed_at
        return True

    def get_servable_export_key_prefixes(self):
        """Also those of its other expansions: it serves the export made from whichever is its default"""
        prefixes = super().get_servable_export_key_prefixes()
        version = copy.copy(self)
        for uri in self.expansions.exclude(uri=self.expansion_uri or '').values_list('uri', flat=True):
            version.expansion_uri = uri  # never saved: the paths of the files made from this expansion
            prefixes += version.get_export_key_prefixes()
        return prefixes

    @staticmethod
    def annotate_expansion_health(queryset):
        """Each version's default expansion's health state and whether it's current, in the same query"""
        # scoped to the version's own expansions, as Collection.expansion is
        default_expansion = Expansion.objects.filter(
            uri=models.OuterRef('expansion_uri'), collection_version_id=models.OuterRef('id'))
        return queryset.annotate(
            expansion_health_data=models.Subquery(default_expansion.values('health')[:1]),
            expansion_health_is_current=models.Subquery(default_expansion.values('health_is_current')[:1]))

    @staticmethod
    def get_expansion_health(version, access):
        """{state, is_current} of the version's default expansion as the reader `access` is for sees it; None until it
        has been computed"""
        if hasattr(version, 'expansion_health_data'):
            health, is_current = version.expansion_health_data, version.expansion_health_is_current
        elif version.expansion_uri:
            health, is_current = version.expansions.filter(uri=version.expansion_uri).values_list(
                'health', 'health_is_current').first() or (None, None)
        else:
            health, is_current = None, None
        state = (get_health_for(health, access) or {}).get('state')
        return {'state': state, 'is_current': is_current} if state else None

    @cached_property
    def locked_source_versions(self):
        return self.get_locked_repo_versions('evaluated_source_versions')

    @cached_property
    def locked_collection_versions(self):
        return self.get_locked_repo_versions('evaluated_collection_versions')

    @property
    def value_set_version_rules(self):
        """Its default expansion's (Expansion.value_set_version_rules), read once for each it's given"""
        expansion_uri, rules = self.__dict__.get('_value_set_version_rules', (None, None))
        if expansion_uri != self.expansion_uri:
            rules = get(self.expansion, 'value_set_version_rules')
            self._value_set_version_rules = (self.expansion_uri, rules)
        return rules

    @property
    def wildcard_pins(self):
        """Its default expansion's (Expansion.wildcard_pins), read once for each it's given"""
        expansion_uri, pins = self.__dict__.get('_wildcard_pins', (None, {}))
        if expansion_uri != self.expansion_uri:
            pins = get(self.expansion, 'wildcard_pins') or {}
            self._wildcard_pins = (self.expansion_uri, pins)
        return pins

    @property
    def version_rules(self):
        """Its default expansion's (Expansion.version_rules), read once for each it's given"""
        expansion_uri, rules = self.__dict__.get('_version_rules', (None, None))
        if expansion_uri != self.expansion_uri:
            rules = get(self.expansion, 'version_rules')
            self._version_rules = (self.expansion_uri, rules)
        return rules

    def get_locked_repo_versions(self, relation):
        expansion = self.expansion if CollectionReference.is_expansion_locked_repo_version_on() else None
        return list(getattr(expansion, relation).filter(is_active=True).order_by('-id')) if expansion else []

    def get_reusable_automatic_expansion(self):
        """Its automatic expansion, by whatever name, if it can be reused (is_reusable_as_automatic); its default first,
        else the newest. Read under lock_for_new_expansion, so one is made only when none can be"""
        expansions = self.expansions.filter(
            models.Q(is_automatic=True) | models.Q(
                is_automatic__isnull=True, mnemonic=Expansion.get_auto_expand_mnemonic(self.version)),
            is_active=True).order_by('-id')
        reusable = [expansion for expansion in expansions if expansion.is_reusable_as_automatic]
        default = next((expansion for expansion in reusable if expansion.uri == self.expansion_uri), None)
        return default or (reusable[0] if reusable else None)

    def replace_head_resources(self, expansion, references=True):
        """In this version's references and expansion, each HEAD resource becomes its latest resource version"""
        for field, klass in (('concept', Concept), ('mapping', Mapping)):
            if references:
                through = getattr(CollectionReference, f'{field}s').through
                Expansion.replace_head_rows(
                    through.objects.filter(reference__collection_id=self.id), 'reference', field, klass)
            through = getattr(Expansion, f'{field}s').through
            Expansion.replace_head_rows(through.objects.filter(expansion_id=expansion.id), 'expansion', field, klass)
        if expansion.versions_apart:
            Expansion.replace_head_memberships(expansion)

    @property
    def active_references(self):
        return self.references.count()

    @property
    def last_concept_update(self):
        updated_at = None
        if self.expansion_uri:
            updated_at = get(
                self.expansion.concepts.aggregate(max_updated_at=Max('updated_at')), 'max_updated_at', None)
        return updated_at

    @property
    def last_mapping_update(self):
        updated_at = None
        if self.expansion_uri:
            updated_at = get(
                self.expansion.mappings.aggregate(max_updated_at=Max('updated_at')), 'max_updated_at', None)
        return updated_at

    @property
    def expansions_url(self):
        return self.uri + 'expansions/'

    def get_concepts_queryset(self):
        expansion = self.expansion
        return expansion.concepts.filter() if expansion else Concept.objects.none()

    def get_mappings_queryset(self):
        expansion = self.expansion
        return expansion.mappings.filter() if expansion else Mapping.objects.none()

    @property
    def retired_concepts_count(self):
        return self._count_retired_members(Concept)

    @property
    def retired_mappings_count(self):
        return self._count_retired_members(Mapping)

    def _count_retired_members(self, model):
        # looks up each member: joined, the planner reads every retired row there is, whatever the collection's size
        expansion = self.expansion
        if not expansion:
            return 0
        resource = model.__name__.lower()
        is_retired = Exists(model.objects.filter(id=OuterRef(f'{resource}_id'), retired=True))
        return getattr(Expansion, f'{resource}s').through.objects.filter(expansion_id=expansion.id).aggregate(
            count=models.Count('id', filter=is_retired))['count']

    @staticmethod
    def get_default_expansion_or_raise(version):
        expansion = version.expansion
        if not expansion:
            raise ValidationError(f"Collection version '{version.uri}' has no default expansion to compare.")
        return expansion

    @staticmethod
    def _with_version_meta_uris(result, version1, version2):
        result['meta']['version1']['uri'] = version1.uri
        result['meta']['version2']['uri'] = version2.uri
        return result

    @staticmethod
    def compare(version1, version2, verbosity=0):
        expansion1 = Collection.get_default_expansion_or_raise(version1)
        expansion2 = Collection.get_default_expansion_or_raise(version2)
        result = Expansion.compare(expansion1, expansion2, verbosity)
        return Collection._with_version_meta_uris(result, version1, version2)

    @staticmethod
    def changelog(version1, version2, verbosity=0):
        expansion1 = Collection.get_default_expansion_or_raise(version1)
        expansion2 = Collection.get_default_expansion_or_raise(version2)
        result = Expansion.changelog(expansion1, expansion2, verbosity)
        return Collection._with_version_meta_uris(result, version1, version2)

    def get_owner_viewable_versions_criteria(self, klass):
        """A filter of klass's repo versions this collection's owner can view, as its builds evaluate references
        (can_be_viewed_by): publicly viewable ones (their HEAD public too), the owner's own, and a user's orgs'"""
        if self.organization_id:
            return klass.get_viewable_versions_criteria(None) | models.Q(organization_id=self.organization_id)
        return klass.get_viewable_versions_criteria(self.user) or models.Q()

    def owner_can_view(self, repo_version):
        """get_owner_viewable_versions_criteria for one repo version"""
        return repo_version.can_be_viewed_by(self.parent)

    def get_reference_systems(self, expression):
        """
        (reference, the code system version it resolves to now) for each of this version's references with that
        expression and a system, as an expansion evaluates them: includes, then excludes. Resolved one at a time.
        """
        for reference in self.references.filter(expression=expression).exclude(system=None).exclude(
                system='').order_by('-include', 'id'):
            yield reference, reference.resolve_expression_system_version

    @property
    def references_distribution(self):
        return {
            'include': self.references.filter(include=True).count(),
            'exclude': self.references.filter(include=False).count(),
            'concepts': self.references.filter(reference_type=CONCEPT_REFERENCE_TYPE).count(),
            'mappings': self.references.filter(reference_type=MAPPING_REFERENCE_TYPE).count(),
            'total': self.active_references,
        }

    @property
    def referenced_sources_distribution(self):
        from core.sources.serializers import SourceVersionMinimalSerializer
        result = {}
        expansion = self.expansion
        for reference in self.references.filter(include=True):
            given = expansion.get_source_versions_given(reference) if expansion else None
            version = reference.own_system_version if given is None else get(given, '0')
            if version:
                _result = get(result, version.uri)
                if not _result:
                    _result = {
                        **SourceVersionMinimalSerializer(version).data,
                        'distribution': {'include_reference': True, 'concepts': 0, 'mappings': 0, 'references': 0},
                    }
                _result['distribution']['concepts'] += reference.concepts.count()
                _result['distribution']['mappings'] += reference.mappings.count()
                _result['distribution']['references'] += 1
                result[version.uri] = _result

        return sorted(result.values(), key=lambda summary: get(summary, 'distribution.references'), reverse=True)

    @property
    def referenced_collections_distribution(self):
        from core.collections.serializers import CollectionVersionMinimalSerializer
        result = {}
        for reference in self.references.filter(include=True):
            versions = reference.resolve_valueset_versions
            for version in versions:
                if version:
                    _result = get(result, version.uri)
                    if not _result:
                        _result = {
                            **CollectionVersionMinimalSerializer(version).data,
                            'distribution': {'include_reference': True, 'concepts': 0, 'mappings': 0, 'references': 0},
                        }
                    _result['distribution']['concepts'] += reference.concepts.count()
                    _result['distribution']['mappings'] += reference.mappings.count()
                    _result['distribution']['references'] += 1
                    result[version.uri] = _result

        return sorted(result.values(), key=lambda summary: get(summary, 'distribution.references'), reverse=True)

    def _get_resource_facet_filters(self, filters=None):
        _filters = {
            'collection': self.mnemonic,
            'collection_owner_url': to_owner_uri(self.uri),
            'expansion': self.expansion.mnemonic if self.expansion_uri else '_NON_EXISTING_EXPANSION_',
            'retired': False,
            'collection_version': self.version
        }

        return {**_filters, **(filters or {})}

    def get_brief_serializer(self):
        from core.collections.serializers import CollectionVersionMinimalSerializer, CollectionMinimalSerializer
        return CollectionMinimalSerializer if self.is_head else CollectionVersionMinimalSerializer

    @staticmethod
    def get_export_task_function():
        from core.common.tasks import export_collection
        return export_collection

    def get_export_task(self):
        return Task.find(name__iendswith='export_collection', args__contains=[self.id])

    def get_index_concepts_task(self):
        expansion = self.expansion
        task = None
        if expansion:
            task = Task.find(name__iendswith='index_expansion_concepts', args__contains=[expansion.id])
        return task

    def get_index_mappings_task(self):
        expansion = self.expansion
        task = None
        if expansion:
            task = Task.find(name__iendswith='index_expansion_mappings', args__contains=[expansion.id])
        return task

    def get_seed_new_version_task(self):
        """Its default expansion's latest build, which is queued with the expansion's id first"""
        expansion = self.expansion
        task = None
        if expansion:
            task = Task.find(name__iendswith='seed_children_to_expansion', args__0=expansion.id)
        return task

    @property
    def is_seeding_references(self):
        """Its version create's seed hasn't finished, so HEAD's references may not be copied to it yet"""
        return not self.is_head and Task.objects.filter(
            name__iendswith='seed_children_to_new_version', args__0='collection', args__1=self.id
        ).exclude(state__in=(SUCCESS, FAILURE, REVOKED, REJECTED)).exists()

    def get_changelog_task(self):
        return self.get_changelog_task_by_name('collection_version_compare')

    def get_tasks(self):
        seed_task = self.get_seed_new_version_task()
        index_concepts_task = self.get_index_concepts_task()
        index_mappings_task = self.get_index_mappings_task()
        export_task = self.get_export_task()
        changelog_task = self.get_changelog_task()

        return {
            'seeded_concepts': seed_task,
            'seeded_mappings': seed_task,
            'indexed_concepts': index_concepts_task,
            'indexed_mappings': index_mappings_task,
            'exported': export_task,
            'changelog': changelog_task,
        }


class ReferencedConcept(models.Model):
    reference = models.ForeignKey('collections.CollectionReference', on_delete=models.CASCADE)
    concept = models.ForeignKey('concepts.Concept', on_delete=models.CASCADE)


class ReferencedMapping(models.Model):
    reference = models.ForeignKey('collections.CollectionReference', on_delete=models.CASCADE)
    mapping = models.ForeignKey('mappings.Mapping', on_delete=models.CASCADE)


class ConceptMembership(models.Model):
    """
    A concept member of an expansion as one version of its own source selected it (MemberVersions).
    Only a build that follows FHIR's rules records these, so a concept version two releases share is a member of each
    one it was included from. The database deletes a row with its expansion, concept or source version (the foreign
    keys cascade there, so a delete through Django never reads this table).
    """
    class Meta:
        db_table = 'collection_expansions_concept_memberships'
        constraints = [UniqueConstraint(
            fields=['expansion', 'concept', 'source_version'], name='expansion_concept_membership_unique')]

    id = models.BigAutoField(primary_key=True)
    expansion = models.ForeignKey(
        'collections.Expansion', on_delete=models.DO_NOTHING, db_constraint=False, db_index=False,
        related_name='concept_memberships')
    concept = models.ForeignKey(
        'concepts.Concept', on_delete=models.DO_NOTHING, db_constraint=False, related_name='expansion_memberships')
    source_version = models.ForeignKey(
        'sources.Source', on_delete=models.DO_NOTHING, db_constraint=False, related_name='+')


class MemberVersions:
    """
    The source version that selected each concept member of an expansion, as FHIR's rules need it
    (ExpansionEvaluation.fhir_rules): two versions of one code system kept apart. Without those rules an expansion's
    members are concept versions, a build keeps the newest version of each concept, and an exclusion removes every
    version of each concept it selects; nothing here reads or writes ConceptMembership.

    Expansion.add_references asks whether a build follows those rules only once it meets something they could change: a
    reference or exclusion evaluated in a second version of one source, a reference with value sets, versionsMatch, or
    an expansion that already keeps versions apart. Until then, an exclusion removes the same either way. Under them
    (Expansion.versions_apart):

    - Each concept member records the version of its own source that selected it (ConceptMembership): the version its
      reference was evaluated in, or, for a concept of another source that a cascade reached, that source's HEAD. A
      concept version two releases share is a member of each one it was included from. The expansion's concepts are
      those that have a membership; its mappings are kept as they always were.
    - One member per concept per source version: the newest concept version that version selected.
    - Exclusions, as the HL7 Terminology Ecosystem IG's overload cases have them. One that names codes or filters in a
      version it states removes them from that version only. Any other (a whole version, or one that states no version)
      removes what it holds from every version of its source: at a member's version when it can be evaluated there (it
      states no version, or a wildcard that names it, and force-system-version doesn't fix its version), else as it
      holds them in its own version. A concept of another source that a cascade reached goes when the exclusion's own
      selection holds it, as before. A reference to a concept version removes that concept version (REF-12). An
      exclusion with value sets and no system removes, in each version, the members every value set it names holds
      there.
    - versionsMatch (an expansion parameter, the value set's own): false keeps every exclusion to its own version; true
      removes in every version, and keeps each concept once, in the newest version that has it (by its source's declared
      version algorithm, else the most recently created; HEAD newest).
    - A value set that a reference with a system names (an intersection) holds a candidate concept in a version when its
      own members include that concept in that version; or when one of its includes of that source that can be evaluated
      in that version selects it there and its exclusions leave it; and, when none of its includes of that source can be
      evaluated in that version, when it has that concept at all. It also holds, by code, a candidate whose code it has
      as a member in another copy of that code system version that the public can view: a source version with the same
      canonical URL and version, as FHIR names a code by (system, version, code), codes compared as FHIR spells them. A
      code system a request carries beside a stored one is loaded as such a copy, its concepts new rows. A reference
      with value sets and no system takes the first one's members, each in its version, that the others hold there.
    - A value set whose expansion was built without these rules holds each member in the versions it recorded for its
      source that contain that concept version; for a source it recorded none of, as before OCL recorded them, in those
      its references resolve to now. One none of them holds is held by who holds it (unrecorded_placements): its
      source's HEAD, else each live release, else each draft or retired release, else HEAD. A reference with value sets
      is always evaluated: what was saved for it held them by concept version.
    - Readers (health, comparison, FHIR's $expand) take a member with no membership left (its source version was
      deleted) as one whose version isn't known.
    - An expansion keeps the rules it was built under until something builds it from all its references (a rebuild, a
      release, a new expansion) or it's given its first: Expansion.versions_apart says which. None: without these rules,
      and an edit of it keeps no versions apart, as without them. False: under them, with one version of each source. An
      edit that meets a second one records each member in the one its source had; the expansion keeps them apart from
      then on.
    - An edit of an expansion built under them leaves what it doesn't select. The collection's other exclusions take
      away only what an add brings in. A removal takes away what the references removed selected, in every version, and
      then adds again only those concepts and mappings, as the includes that selected them too do now.
    - Without the rules, nothing touches the memberships of an expansion built under them: a build, or an edit that
      meets two versions of a source, clears versions_apart. Its members are then one version a concept, and the next
      build under the rules clears what's left.

    One build's memberships (Expansion.add_references): undecided until the build meets something they could change,
    when it asks the build's evaluation, once, whether it follows FHIR's rules. Then on (memberships recorded and kept
    apart, as above) or off (as OCL has always built). While undecided, what each include added is kept in
    memory, so turning on later records it too.
    """

    def __init__(  # pylint: disable=too-many-arguments
            self, expansion, evaluation, references, from_scratch=False, is_edit=False, is_add=False, given_ids=(),
            only=None):
        self.expansion, self.evaluation, self.from_scratch = expansion, evaluation, from_scratch
        self.is_edit, self.is_add = is_edit, is_add  # an edit can also be a removal's re-add, or a refresh of results
        self.given_ids = set(given_ids)  # an add's own references: the others are the collection's other exclusions
        self.kept_to = None  # an edit's, under the rules: the last id of the memberships it found
        # after a removal, {'concepts': versioned object ids, 'mappings': the same}: the only ones its includes bring in
        self.only = only and {rel: set(only[rel]) - {None} for rel in ('concepts', 'mappings')}
        self.version_rules = None  # the build's VersionRules, once it has them
        self.on = None
        # an add under rules other than those it was built under: Expansion.add_references rebuilds it
        self.rebuild = False
        self.reevaluating = True  # whether the build evaluates its references (Expansion.add_references says)
        self.replaying = set()  # the value set versions whose includes are being evaluated again (ImportedValueSet)
        self.versions_match = ExpansionParameters.versions_match(expansion.parameters)
        self.met = None  # source: the ids of the versions references were evaluated in, and those it recorded
        self.captured = []  # (version, ids of the concepts it added) for each include while undecided
        self.heads = {}  # source: its HEAD's id
        self.imports = {}  # value set version id: its ImportedValueSet
        self.evaluated_again = {}  # reference id: the ids of the value set versions it read evaluated again
        if expansion.versions_apart or evaluation.knows_fhir_rules or self.versions_match or any(
                reference.valueset for reference in references):
            self.decide()
        # whether it's an edit of an expansion built under the rules, which leaves the members it doesn't select
        self.leaves_others = is_edit and expansion.versions_apart is not None and bool(evaluation.fhir_rules)

    @property
    def memberships(self):
        return ConceptMembership.objects.filter(expansion_id=self.expansion.id)

    def decide(self):
        if self.on is not None:
            return
        expansion = self.expansion
        self.on = bool(self.evaluation.fhir_rules)
        if self.on and expansion.versions_apart is None and not self.is_whole:
            self.on, self.captured = False, []  # built without the rules: an edit of it follows OCL's own
        elif self.on:
            if self.from_scratch or not expansion.versions_apart:  # none kept from before, or left from before
                self.memberships.delete()
            else:  # none of a concept no longer a member
                members = set(expansion.concepts.values_list('id', flat=True))  # (not a NOT IN: see dedupe)
                self.memberships.filter(id__in=[
                    membership_id for membership_id, concept_id in self.memberships.values_list('id', 'concept_id')
                    if concept_id not in members]).delete()
            if not expansion.versions_apart:
                if self.is_edit:
                    self.record_members()
                else:  # one that started reading saved results has nothing to record: rebuilt
                    self.rebuild = not self.reevaluating
                self.set_versions_apart(True)
            if self.is_edit:
                self.kept_to = self.memberships.aggregate(last=Max('id'))['last'] or 0
            captured, self.captured = self.captured, []
            still = set(expansion.concepts.filter(
                id__in={concept_id for _, ids in captured for concept_id in ids}).values_list('id', flat=True))
            for version, ids in captured:
                self.write(version, ids & still)
        else:
            self.captured = []
            if expansion.versions_apart is not None:  # built under the rules before: no longer, and its memberships are
                self.set_versions_apart(None)  # left unread (a build under the rules clears them)

    def record_members(self):
        """The members an edit finds, each in the one version its source had (legacy_memberships). Those it added before
        it met a second one are recorded where they were evaluated (captured)"""
        added = {concept_id for version, ids in self.captured if version for concept_id in ids}
        ConceptMembership.objects.bulk_create([
            ConceptMembership(expansion_id=self.expansion.id, concept_id=concept_id, source_version_id=version_id)
            for concept_id, version_id in self.expansion.get_legacy_memberships() if concept_id not in added
        ], ignore_conflicts=True, batch_size=MEMBERSHIP_BATCH_SIZE)

    def leaves_found(self, exclusion):
        """Whether a reference is an exclusion that leaves the members an edit found: one it doesn't add"""
        return self.leaves_others and not exclusion.include and exclusion.id not in self.given_ids

    def within_reach(self, exclusion):
        """The memberships an exclusion may take away"""
        if not self.leaves_found(exclusion):
            return self.memberships
        return self.memberships.filter(id__gt=self.kept_to) if self.only is None else self.memberships.filter(
            concept__versioned_object_id__in=self.only['concepts'])

    def brought_in(self, exclusion, concepts):
        """within_reach while undecided, when nothing is recorded: of the concepts (a queryset) it selects"""
        return concepts.filter(versioned_object_id__in=Concept.objects.filter(
            id__in=set().union(*(ids for _, ids in self.captured))).values('versioned_object_id')
        ) if self.leaves_found(exclusion) else concepts

    def brought_in_ids(self, exclusion, concept_ids):
        return set(self.brought_in(exclusion, Concept.objects.filter(id__in=concept_ids)).values_list(
            'id', flat=True)) if concept_ids and self.leaves_found(exclusion) else concept_ids

    def wanted(self, concepts, mappings):
        """Of what an include selected (querysets), what the build takes (`only`)"""
        return (concepts, mappings) if self.only is None else tuple(
            found.model.objects.filter(id__in=found.model.ids_of(found, self.only[rel]))
            for rel, found in (('concepts', concepts), ('mappings', mappings)))

    def wanted_ids(self, concept_ids):
        return concept_ids if self.only is None else set(
            Concept.ids_of(Concept.objects.filter(id__in=concept_ids), self.only['concepts']))

    @cached_property
    def is_whole(self):
        """Whether what the expansion holds after the build is all this build's: it's built from all its references, or
        for a request, or given its first. The collection's counts, which its row holds, only spare an add to one with
        members the question whether it has other references"""
        version = self.expansion.collection_version
        return not self.is_edit or self.evaluation.is_request_time or self.is_add and not (
            version.active_concepts or version.active_mappings or
            version.references.exclude(id__in=self.given_ids).exists())

    @property
    def is_built_under(self):
        """Whether the expansion is one built under FHIR's rules, when the build follows them"""
        return self.expansion.versions_apart is not None or self.is_whole

    def finish(self):
        """Records how the build went, for health (Expansion.built_under_fhir_rules, evaluated_again). A whole build
        sets both. An add of references under other rules than the members' makes the first not known, and records the
        second for references that have no record: one the build recorded keeps it, as its members are that build's.
        A removal's re-add (is_add False, on either path) changes neither. A whole build that met nothing the rules
        could change also records whether it kept versions apart"""
        if self.evaluation.is_request_time:
            return
        expansion = self.expansion
        again = {reference_id: sorted(ids) for reference_id, ids in self.evaluated_again.items()}
        fields = {}
        if self.is_whole:
            fields = {'built_under_fhir_rules': bool(self.evaluation.fhir_rules), 'evaluated_again': again}
        elif self.is_add and self.given_ids:  # an add that brought references in
            # the rules its version parameters followed, if it asked (Expansion.add_references): its memberships may
            # follow OCL's own, as an edit of one built without them does (MemberVersions.decide)
            followed = bool(self.evaluation.fhir_rules) if self.evaluation.knows_fhir_rules else None
            if followed is not None and expansion.built_under_fhir_rules not in (None, followed):
                fields['built_under_fhir_rules'] = None
            if expansion.evaluated_again is not None and set(again) - set(expansion.evaluated_again):
                fields['evaluated_again'] = {**again, **expansion.evaluated_again}
        fields = {name: value for name, value in fields.items() if getattr(expansion, name) != value}
        if fields:
            for name, value in fields.items():
                setattr(expansion, name, value)
            Expansion.objects.filter(id=expansion.id).update(**fields)
        if self.is_whole and self.on is None:
            built_under = False if expansion.built_under_fhir_rules else None
            if expansion.versions_apart is not built_under:
                self.set_versions_apart(built_under)

    def set_versions_apart(self, value):
        self.expansion.versions_apart = value
        Expansion.objects.filter(id=self.expansion.id).update(versions_apart=value)

    def meet(self, versions):
        """The versions a reference is evaluated in: a second version of one source decides, counting those a build
        that adds to the expansion finds it recorded before"""
        if self.on is not None or not versions:
            return
        if self.met is None:
            self.met = {}
            if not self.from_scratch:
                for relation in ('explicit_source_versions', 'evaluated_source_versions'):
                    for version in getattr(self.expansion, relation).all():
                        self.met.setdefault(version.repository_key, set()).add(version.id)
        for version in versions:
            met = self.met.setdefault(version.repository_key, set())
            met.add(version.id)
            if len(met) > 1:
                self.decide()
                return

    def head_id(self, version):
        """The id of the HEAD of the source `version` is a version of"""
        from core.sources.models import Source
        if version.version == HEAD:
            return version.id
        key = version.repository_key
        if key not in self.heads:
            self.heads[key] = Source.objects.filter(version.get_repository_q(), version=HEAD).values_list(
                'id', flat=True).first()
        return self.heads[key]

    def canonical_url(self, version):
        """The canonical URL of the code system `version` is a version of: its own, else its HEAD's"""
        from core.sources.models import Source
        return version.canonical_url or Source.objects.filter(id=self.head_id(version)).values_list(
            'canonical_url', flat=True).first()

    def forced(self, reference):
        rules = self.version_rules
        return bool(rules and rules.force and rules.applies_to(reference) and rules.force.find(
            *rules.keys_of(reference)))

    # --- recording ---
    def capture(self, versions, concepts_updated):
        """What an include evaluated in `versions` added while undecided (concepts_updated: the queryset it added, or
        False), for decide(). One that no longer resolves has no version, and adds what was saved for it"""
        if self.on is None and concepts_updated is not False:
            self.captured.append((versions[0] if versions else None, {concept.pk for concept in concepts_updated}))

    def record(self, version, concept_ids):
        """Concepts `version` selected that the build included: written when on, captured while undecided"""
        if self.on:
            self.write(version, concept_ids)
        elif self.on is None and concept_ids:
            self.captured.append((version, set(concept_ids)))

    def record_found(self, results, included, batch):
        """What code references a CodeReferenceBatch evaluated found in each version, of the concepts `included`,
        recorded once a version"""
        by_version = {}
        for reference, versions, _ in results:
            for version, concept_id in batch.found_by_version(reference, versions):
                if concept_id in included:
                    by_version.setdefault(version, set()).add(concept_id)
        for version, concept_ids in by_version.items():
            self.record(version, concept_ids)

    def write(self, version, concept_ids):
        """Memberships in `version` of these concepts (none when it's None, as capture can say); a concept of another
        source at that source's HEAD"""
        if not concept_ids or not version:
            return
        head_id = self.head_id(version)
        ConceptMembership.objects.bulk_create([
            ConceptMembership(expansion_id=self.expansion.id, concept_id=concept_id,
                              source_version_id=version.id if parent_id == head_id else parent_id)
            for concept_id, parent_id in Concept.objects.filter(id__in=concept_ids).values_list('id', 'parent_id')
        ], ignore_conflicts=True, batch_size=MEMBERSHIP_BATCH_SIZE)

    # --- includes and exclusions ---
    def include(self, selection, apply_parameters):
        """Each (version, concepts) a reference selected, with the expansion's parameters applied, added and recorded
        in that version: the concepts it added (a queryset), or False when it selected nothing"""
        included, found = set(), False
        for version, concepts in selection:
            if not concepts.exists():
                continue
            found = True
            ids = set(apply_parameters(concepts, True).values_list('id', flat=True))
            if ids:
                self.expansion.concepts.add(*ids)
                self.write(version, ids)
                included |= ids
        return Concept.objects.filter(id__in=included) if found else False

    def exclude(self, reference, selection):
        """
        Takes away what an exclusion removes (the module says what): (version, concepts) for each version it was
        evaluated in. The concepts no longer members (a queryset), or False when it selected nothing
        """
        if reference.resource_version:
            # what it selected decides: those concept versions, in every version (but its own, versionsMatch false)
            selection = [(version, concepts) for version, concepts in selection if concepts.exists()]
            if not selection:
                return False
            doomed = reduce(or_, (
                models.Q(concept_id__in=concepts.values('id'), **(
                    {'source_version_id': version.id} if self.versions_match == 'false' else {}))
                for version, concepts in selection))
        elif not reference.system:  # in each version, what every value set it names holds there, as it selects
            if not self.imported(reference) or reference.unapplied_valuesets:
                return False
            doomed = self.removed_by_value_sets(reference)
        elif not selection:  # one with a system can hold concepts at another version than its own
            return False
        else:
            doomed = self.removed_by(reference, selection)
        memberships = self.memberships
        doomed = self.within_reach(reference).filter(doomed)
        concept_ids = set(doomed.values_list('concept_id', flat=True))
        doomed.delete()
        gone = concept_ids - set(memberships.filter(concept_id__in=concept_ids).values_list('concept_id', flat=True))
        if gone:
            self.expansion.concepts.remove(*gone)
        return Concept.objects.filter(id__in=gone)

    def removed_by(self, reference, selection):
        """The memberships an exclusion with a system removes (a Q): in each version of its source they're in; and
        those of concepts of other sources (a cascade reaches them) that its own selection holds"""
        from core.sources.models import Source
        own = {version.id: concepts for version, concepts in selection}
        scoped, forced = reference.is_scoped(self.versions_match), self.forced(reference)
        source = selection[0][0]
        doomed = ~source.get_repository_q('source_version__') & Concept.versioned_object_q(
            list(own.values()), 'concept__versioned_object_id')
        for version in Source.objects.filter(
                source.get_repository_q(), id__in=self.within_reach(reference).values('source_version_id')):
            if version.id in own:
                held = [own[version.id]]
            elif scoped:
                continue
            elif reference.can_be_evaluated_at(version, forced):
                held = [reference.get_concepts(version)[0]]
            else:
                held = list(own.values())
            doomed |= models.Q(source_version_id=version.id) & Concept.versioned_object_q(
                    held, 'concept__versioned_object_id')
        return doomed

    def removed_by_value_sets(self, reference):
        """The memberships an exclusion with value sets and no system removes (a Q): in each version they're in, those
        every value set it names holds there"""
        from core.sources.models import Source
        memberships, doomed = self.within_reach(reference), models.Q(pk__in=[])
        for version in Source.objects.filter(id__in=memberships.values('source_version_id')):
            held = self.held_by_value_sets(reference, version, Concept.objects.filter(
                id__in=memberships.filter(source_version_id=version.id).values('concept_id')))
            doomed |= models.Q(source_version_id=version.id) & Concept.versioned_object_q(
                    [held], 'concept__versioned_object_id')
        return doomed

    def held_by_value_sets(self, reference, version, candidates):
        """Of the candidates (concepts in `version`), those every value set a reference with no system names holds
        there, as it selects them (its code, its filter)"""
        for value_set in self.imported(reference):
            candidates = value_set.held_at(version, candidates)
        if reference.code:
            candidates = candidates.filter(mnemonic=decode_string(reference.code))
        if reference.should_apply_filter():
            candidates = reference._apply_filters(candidates, candidates.model)  # pylint: disable=protected-access
        return candidates

    def exclude_found(self, results, batch):
        """Code references a CodeReferenceBatch evaluated, each taken away as an exclusion: the ids of the concepts no
        longer members"""
        excluded = set()
        for reference, versions, _ in results:
            found = dict(batch.found_by_version(reference, versions))
            removed = self.exclude(reference, [
                (version, Concept.objects.filter(id=found[version]) if version in found else Concept.objects.none())
                for version in versions])
            if removed is not False:
                excluded |= set(removed.values_list('id', flat=True))
        return excluded

    def dedupe(self):
        """One membership per concept per version, the newest concept version; with versionsMatch true, each concept
        once, in its newest version. The expansion's concepts are then those that have one"""
        from core.sources.models import Source
        # worked out here from one read. A NOT IN or a join over them can take PostgreSQL minutes: past its work_mem
        # (130,000 memberships at its default), or while it has no statistics of a new expansion's
        rows = list(self.memberships.values_list(
            'id', 'concept_id', 'source_version_id', 'concept__versioned_object_id'))
        kept = {}
        for row in rows:
            if row[2:] not in kept or row[1] > kept[row[2:]][1]:
                kept[row[2:]] = row
        if self.versions_match == 'true':
            rank = Source.rank_versions(Source.objects.filter(id__in={version_id for version_id, _ in kept}))
            newest = {}
            for (version_id, concept), row in kept.items():
                if concept not in newest or rank[version_id] < rank[newest[concept][2]]:
                    newest[concept] = row
            kept = newest
        kept_ids = {row[0] for row in kept.values()}
        # a member with no membership (its version was deleted) stays, its version not known
        unknown = set() if self.from_scratch else set(self.expansion.concepts.values_list('id', flat=True)) - {
            row[1] for row in rows}
        self.memberships.filter(id__in=[row[0] for row in rows if row[0] not in kept_ids]).delete()
        self.expansion.concepts.set(unknown.union(self.memberships.values_list('concept_id', flat=True)))

    # --- value sets ---
    def imported(self, reference):
        """The value sets a reference names, as an intersection reads them, those it can apply"""
        found = []
        imports = reference.value_set_imports  # under the expansion's version parameters (ValueSetImports)
        for version in reference.resolve_valueset_versions:
            expansion = reference.valueset_expansions.get(version.id)
            if expansion:
                # by what it read, and how: one version can be read as built, or evaluated again under other parameters
                key = (version.id, id(expansion), id(imports))
                if key not in self.imports:
                    self.imports[key] = ImportedValueSet(self, version, expansion, imports)
                found.append(self.imports[key])
                read = self.evaluated_again.setdefault(str(reference.id), set())  # one read as it was is recorded too
                if expansion.id is None:  # an EvaluatedImport: evaluated again, not read as it was
                    read.add(version.id)
        return found

    def import_versions(self, reference):
        """The source versions a reference with value sets and no system is evaluated in: those the first value set
        has members in, but one its evaluation answers as not found (ExpansionEvaluation.hides: at request time, one the
        caller can't view), as a reference to a code system finds nothing there"""
        imported = self.imported(reference)
        if not imported or reference.unapplied_valuesets:
            return []
        return [version for version in imported[0].versions if not reference.evaluation.hides(version)]

    def candidates(self, reference, system_version, member_version):
        """
        The concepts a reference with value sets starts from (CollectionReference.get_resource_queryset_from_system_and_
        valueset): with a system, those of `system_version` that every value set holds there; with none, the first
        value set's members in `member_version` that the others hold there. None when a value set can't be applied
        """
        if reference.unapplied_valuesets:
            return None
        imported = self.imported(reference)
        if system_version is not None:
            version, queryset = system_version, reference.get_system_queryset('concepts', system_version)
            if queryset is None:
                return None
        else:
            if not imported:
                return None
            version, queryset = member_version, imported[0].members_at(member_version)
            imported = imported[1:]
        for value_set in imported:
            queryset = value_set.held_at(version, queryset)
        return queryset


class ImportedValueSet:
    """A value set version a reference names, with its default expansion, as an intersection under FHIR's rules reads
    it (the module says how)"""

    def __init__(self, member_versions, collection_version, expansion, imports=None):
        self.member_versions, self.collection_version, self.expansion = member_versions, collection_version, expansion
        # how its own references read their imports, as its evaluation under the expansion's version parameters would
        self.imports = imports.inner(collection_version) if imports else None
        self.versions_match = ExpansionParameters.versions_match(expansion.parameters)
        self.keeps_versions_apart = bool(expansion.versions_apart)
        self.by_code = {}  # version id: held_by_code's Q

    @cached_property
    def recorded_ids(self):
        """The source versions its expansion recorded and, for its members of sources it recorded none of (OCL built it
        before it recorded them), those its references resolve to, but one the owner of the collection importing it
        (at request time, the caller) can't view"""
        from core.sources.models import Source
        recorded = set(self.expansion.explicit_source_versions.values_list('id', flat=True)) | set(
            self.expansion.evaluated_source_versions.values_list('id', flat=True))
        head_id, can_view = self.member_versions.head_id, self.member_versions.evaluation.can_view
        head_ids = {head_id(version) for version in Source.objects.filter(id__in=recorded)}
        if self.expansion.concepts.exclude(parent_id__in=head_ids).exists():
            importer = CollectionReference(collection=self.member_versions.expansion.collection_version)
            recorded |= {version.id for version in self.resolve_references() if
                         head_id(version) not in head_ids and can_view(version, importer)}
        return recorded

    def resolve_references(self):  # pylint: disable=too-many-locals
        """
        The source versions a build without the rules would record for its references now, resolved as it would: the one
        each states; for one that states none, the one its system-version gives, else the latest release, else HEAD; and
        for a concept version, the one those used, else the same. Each way of naming a source is resolved once, however
        many references use it.
        """
        evaluation = ExpansionEvaluation(fhir_rules=False)
        namespace = Expansion.get_system_version_namespace(self.collection_version.parent_url)
        given = {
            version.repository_key: version for _, version in Expansion.resolve_system_version_entries(
                ExpansionParameters.get_system_version(self.expansion.parameters), namespace, evaluation) if version.id}
        references = self.collection_version.references.filter(system__isnull=False)
        no_concept_version = models.Q(resource_version__isnull=True) | models.Q(resource_version='')
        used, found = {}, []
        for names_concept_version, named in (
                (False, references.filter(no_concept_version)), (True, references.exclude(no_concept_version))):
            for fields in named.values('system', 'version', 'namespace').order_by().distinct():
                reference = CollectionReference(**fields)
                reference.set_evaluation(evaluation)
                reference.__dict__['resolution_namespace'] = reference.namespace or namespace
                resolved = reference.resolve_expression_system_version
                if resolved and not reference.names_repo_version:
                    key = resolved.repository_key
                    resolved = used.get(key, resolved) if names_concept_version else given.get(key, resolved)
                    used[key] = resolved
                if resolved:
                    found.append(resolved)
        return found

    def membership_ids(self, field, **filters):
        """`field` ('concept_id' or 'source_version_id') of the memberships its expansion records that match
        `filters`: a subquery, or, for an import evaluated in a rolled-back transaction
        (EvaluatedImport), what it read before the rollback"""
        if isinstance(self.expansion, EvaluatedImport):
            return {row[field] for row in self.expansion.memberships if all(
                row[key] == value for key, value in filters.items())}
        return ConceptMembership.objects.filter(expansion_id=self.expansion.id, **filters).values(field)

    @cached_property
    def versions(self):
        """The source versions it has members in"""
        from core.sources.models import Source
        if self.keeps_versions_apart:
            return list(Source.objects.filter(id__in=self.membership_ids('source_version_id')).order_by('id'))
        members = self.expansion.concepts
        at_head, elsewhere = Expansion.get_unrecorded_placements(members, self.recorded_ids)
        return list(Source.objects.filter(
            models.Q(id__in=self.recorded_ids, concepts__in=members.values('id')) |
            models.Q(id__in=at_head.values('parent_id')) |
            models.Q(id__in=elsewhere.values('source_id'))).distinct().order_by('id'))

    def members_at(self, version):
        """Its concept members in `version` (legacy_memberships' versions for an expansion built without the rules)"""
        if self.keeps_versions_apart:
            return Concept.objects.filter(id__in=self.membership_ids('concept_id', source_version_id=version.id))
        members = self.expansion.concepts
        found = [members.filter(sources__id=version.id).values('id')] if version.id in self.recorded_ids else []
        at_head, elsewhere = Expansion.get_unrecorded_placements(members, self.recorded_ids)
        if version.version == HEAD:
            found.append(at_head.filter(parent_id=version.id).values('id'))
        else:
            found.append(elsewhere.filter(source_id=version.id).values('concept_id'))
        return Concept.ids_in(*found)  # (recorded there, or placed there unrecorded: never an OR of the two)

    @cached_property
    def references(self):
        """
        (include references, exclusions) to a code system, each with the source its system resolves to (the id of its
        HEAD), or that its own force-system-version sends it to; and its exclusions of value sets alone. Read as its
        expansion evaluated them: under the build's evaluation, its value set locks and its default-valueset-version;
        each system written alike resolved once
        """
        resolved, includes, exclusions, value_set_exclusions = {}, [], [], []
        # the namespace its own references resolve in, read once, as Expansion.add_references reads it
        namespace = Expansion.get_system_version_namespace(self.collection_version.parent_url)
        expansion = self.expansion
        locks = list(expansion.evaluated_collection_versions.filter(is_active=True).order_by('-id')) if (
            expansion.built_with or CollectionReference.is_expansion_locked_repo_version_on()) else None
        value_set_versions = self.rules.value_set_versions if self.rules else None
        for reference in self.collection_version.references.all():
            if reference.is_mapping:
                continue
            reference.set_evaluation(self.member_versions.evaluation)
            if not reference.namespace:
                reference.__dict__['resolution_namespace'] = namespace
            if locks is not None or value_set_versions or self.imports:
                reference.set_valueset_locks(locks, value_set_versions, self.imports)
            if not reference.system:
                if not reference.include and reference.valueset:
                    value_set_exclusions.append(reference)
                continue
            key = (
                reference.system, reference.version, reference.resolution_namespace, bool(reference.resource_version))
            if key not in resolved:
                resolved[key] = self.sources_of(reference)
            for head_id in resolved[key][:1] if reference.include else resolved[key]:
                (includes if reference.include else exclusions).append((reference, head_id))
        return includes, exclusions, value_set_exclusions

    def sources_of(self, reference):
        """
        The HEADs of the sources one of its references is read as of, the first for an include: the one its own
        force-system-version sends it to, then the one its system resolves to. An exclusion is read as of both, since
        from its own it takes away what it selects in the forced version, as its expansion's build did.
        """
        rule = self.forced(reference)
        versions = (rule.version if rule is not None else None, reference.resolve_expression_system_version)
        return list(dict.fromkeys(self.member_versions.head_id(version) for version in versions if version))

    @cached_property
    def rules(self):
        """Its expansion's own version parameters under FHIR's rules (VersionRules), or None"""
        return VersionRules.of(self.expansion, self.member_versions.evaluation)

    def forced(self, reference):
        """The VersionRule its own force-system-version fixes a reference's version by, or None"""
        rules = self.rules
        if not rules or not rules.force or not rules.applies_to(reference):
            return None
        return rules.force.find(*rules.keys_of(reference))

    def can_be(self, reference, version):
        """Whether one of its references can be evaluated in `version`: as can_be_at, or, when its own
        force-system-version fixes the reference's version, only in that version"""
        rule = self.forced(reference)
        if rule is not None:
            return bool(rule.version) and rule.version.id == version.id
        return reference.can_be_evaluated_at(version)

    def held_at(self, version, candidates):
        """The candidates (concepts in `version`) it holds there, and those it holds by code (held_by_code). One that
        leads back to a value set being evaluated again holds there only its own members in that version. Its own rule
        on retired concepts (Collection.include_retired) leaves retired candidates out, as its build does"""
        if ExpansionParameters.leaves_retired_out(self.collection_version):
            candidates = ExpansionParameters({}, True, retired_left_out=True).apply(candidates)
        replaying = self.member_versions.replaying
        if self.collection_version.id in replaying:
            held = Concept.versioned_object_q([self.members_at(version)])
        else:
            replaying.add(self.collection_version.id)
            try:
                held = self.held_at_version(version)
            finally:
                replaying.discard(self.collection_version.id)
        return candidates.filter(held | self.held_by_code(version))

    def held_by_code(self, version):
        """
        A Q for the concepts of `version` whose code it has as a member in another copy of that code system version:
        a source version with the same canonical URL and version (never HEAD, which names no version), active, with an
        active HEAD, and both public, since who may view a private one depends on a caller the evaluation doesn't know.
        FHIR names a code by (system, version, code), and the copy's concepts are other rows. Codes compare as FHIR's
        operations spell them (fhir_spelling: OCL may store one percent-encoded); a member row deleted since doesn't
        count. Worked out once a version a build, however many references ask.
        """
        if version.id not in self.by_code:
            self.by_code[version.id] = self.code_matches(version)
        return self.by_code[version.id]

    def code_matches(self, version):
        from core.sources.models import Source
        canonical_url = self.member_versions.canonical_url
        if version.version == HEAD or not canonical_url(version):
            return models.Q(pk__in=[])
        public_head = Source.objects.filter(
            models.Q(organization_id=OuterRef('organization_id')) | models.Q(user_id=OuterRef('user_id')),
            mnemonic=OuterRef('mnemonic'), version=HEAD, is_active=True, retired=False,
            public_access__in=Source.PUBLIC_ACCESS_VALUES)
        copies = Source.objects.filter(Source.get_viewable_versions_criteria(None), Exists(public_head), id__in=[
            other.id for other in self.versions if other.id != version.id and other.version == version.version and
            canonical_url(other) == canonical_url(version)])
        if not copies:
            return models.Q(pk__in=[])
        members = Concept.ids_in(*(self.members_at(copy).values('id') for copy in copies)).filter(is_active=True)
        as_written = members.exclude(mnemonic__contains='%')  # spelled as FHIR spells them
        spelled = {fhir_spelling(code) for code in members.filter(mnemonic__contains='%').values_list(
            'mnemonic', flat=True)}
        encoded = {}  # the version's codes OCL stores percent-encoded, as FHIR spells them: its rows and their HEADs
        for concept_id, head_row_id, code in version.concepts.filter(mnemonic__contains='%').values_list(
                'id', 'versioned_object_id', 'mnemonic'):
            encoded[concept_id] = encoded[head_row_id] = fhir_spelling(code)
        found = spelled | set(as_written.filter(mnemonic__in=holdable(encoded.values())).values_list(
            'mnemonic', flat=True))
        return (~models.Q(mnemonic__contains='%') & (models.Q(mnemonic__in=as_written.values('mnemonic')) | models.Q(
            mnemonic__in=holdable(spelled)))) | models.Q(id__in=[concept_id for concept_id, code in encoded.items()
                                                       if code in found])

    def held_at_version(self, version):
        """A Q for the concepts of `version` it holds there, by its members and includes"""
        head_id = self.member_versions.head_id(version)
        includes = [reference for reference, source in self.references[0] if source == head_id]
        able = [reference for reference in includes if self.can_be(reference, version)]
        if not able:  # none can be at that version: all of them count
            return models.Q(versioned_object_id__in=self.expansion.concepts.values('versioned_object_id'))
        held = [self.members_at(version)]
        codes = {}  # viewer key: (a reference they view for, the codes of those plain code references), one query each
        for reference in able:
            if reference.stated_version == version.version or self.forced(reference):
                continue  # its members in that version are its own
            if reference.is_plain_code_reference:
                codes.setdefault(reference.evaluation.viewer_key(reference), (reference, set()))[1].add(
                    decode_string(reference.code))
            else:
                held.append(self.leaving(self.evaluated(reference, version), version, head_id))
        for reference, viewer_codes in codes.values():
            if reference.evaluation.can_view(version, reference):
                concepts = version.concepts.filter(self.with_codes(version, viewer_codes))
                if version.is_head:
                    concepts = concepts.filter(id=F('versioned_object_id'))
                held.append(self.leaving(concepts, version, head_id))
        return Concept.versioned_object_q(held)

    @staticmethod
    def with_codes(version, codes):
        """A Q for the concepts of `version` with these codes (decoded), as a reference to one code finds it there
        (CodeReferenceBatch): exactly, or in a source that ignores case, for a code with no exact match, the newest
        concept whose code differs from it only in case"""
        from core.collections.filters import codes_ignore_case
        exact = models.Q(mnemonic__in=codes)
        if not codes_ignore_case(version):
            return exact
        matched = set(version.concepts.filter(exact).values_list('mnemonic', flat=True))
        folded = {code.lower() for code in codes if code not in matched}
        if not folded:
            return exact
        concepts = version.concepts.filter(In(Lower('mnemonic'), folded))
        if version.is_head:
            concepts = concepts.filter(id=F('versioned_object_id'))
        newest = {}
        for code, concept_id in concepts.values_list('mnemonic', 'id'):
            newest[code.lower()] = max(concept_id, newest.get(code.lower(), concept_id))
        return exact | models.Q(id__in=newest.values())

    def evaluated(self, reference, version):
        """What one of its references selects in `version`, its own value sets read as this module reads them"""
        reference._member_versions = self.member_versions  # pylint: disable=protected-access
        try:
            return reference.get_concepts(version)[0]
        finally:
            reference._member_versions = None  # pylint: disable=protected-access

    def leaving(self, concepts, version, head_id):
        """The concepts its expansion's parameters and its exclusions of that source leave in `version`"""
        concepts = self.expansion.apply_parameters(concepts, True)
        for exclusion in [reference for reference, source in self.references[1] if source == head_id]:
            rule = self.forced(exclusion)
            own = rule.version if rule is not None else exclusion.own_system_version
            if not own:
                continue
            if own.id == version.id or (
                    not exclusion.is_scoped(self.versions_match) and self.can_be(exclusion, version)):
                removed = self.evaluated(exclusion, version)
            elif exclusion.is_scoped(self.versions_match):
                continue
            else:
                removed = self.evaluated(exclusion, own)
            concepts = concepts.exclude(versioned_object_id__in=removed.values('versioned_object_id'))
        for exclusion in self.references[2]:  # of value sets alone: what all of them hold in `version`, as it selects
            if self.member_versions.imported(exclusion) and not exclusion.unapplied_valuesets:
                removed = self.member_versions.held_by_value_sets(exclusion, version, concepts)
                concepts = concepts.exclude(versioned_object_id__in=removed.values('versioned_object_id'))
        return concepts


class CascadeReleases:
    """
    The version each resource a cascade-and-transform reference splits out is pinned to when no lock decides one: the
    version its system resolved to as the walk evaluated it, which for no version named is the one an unversioned
    reference resolves to (ReferenceResolution.version), the system's latest release. HEAD where that is HEAD (no
    release, as for an unversioned reference), and for a resource of another repository, which the system doesn't
    resolve. Built before get_concepts, which rewrites the reference's version.
    """

    def __init__(self, reference):
        self.reference = reference
        system_version = reference.resolve_system_version
        self.release = None if not system_version or system_version.is_head else system_version
        self.head_id = get(self.release, 'head.id')
        self.release_name = self.name_in_a_version(self.release.version) if self.release else None
        # the ids of what it reached that the release holds, read when the walk wasn't in it (a cascade naming its
        # own source version): what it reached there may not be in the release
        cascade = reference.cascade
        self.held = None if not isinstance(cascade, dict) or not cascade.get('source_version') else set()
        self.key = 'id' if reference.is_static_transform else 'versioned_object_id'
        # an extensional reference names a HEAD row, but a release holds its own revision of it, which may have
        # another id (mnemonic): {versioned object id: the release's revision's mnemonic}, for the resources it reached
        self.codes = {'concepts': {}, 'mappings': {}}  # by type: a concept's id and a mapping's can coincide

    @staticmethod
    def name_in_a_version(name):
        """A release's name as a reference's version holds it: as it is, unless reading it back (decode_string) would
        change it or it holds a character that separates the parts of an expression, then percent-encoded"""
        reads_back = decode_string(name) == name and not set('|:/?#') & set(name)
        return name if reads_back else encode_string(name, safe='')

    def read_held(self, resources, for_mappings):
        """Reads from the release, in one query, which of the resources (a queryset) it holds and, for an extensional
        reference, the id (mnemonic) of its revision of each"""
        if not self.release or (self.held is None and self.reference.is_static_transform):
            return
        members = self.release.mappings if for_mappings else self.release.concepts
        rows = list(members.filter(**{f'{self.key}__in': resources.values(self.key)}).values_list(self.key, 'mnemonic'))
        if self.held is not None:
            self.held = {key for key, _ in rows}
        self.codes['mappings' if for_mappings else 'concepts'].update(rows)

    def name_for(self, resource):
        """The version the resource is pinned to"""
        release = self.release
        if not release or resource.parent_id != self.head_id:
            return HEAD
        if self.held is None or getattr(resource, self.key) in self.held:
            return self.release_name
        latest = resource.latest_source_version  # as before: the newest version holding it, else HEAD
        return self.name_in_a_version(latest.version) if latest else HEAD

    def code_for(self, resource, version, resource_type):
        """The mnemonic a reference pinned to `version` finds the resource by: its revision's in the release"""
        if version != self.release_name:
            return resource.mnemonic
        return self.codes[resource_type].get(getattr(resource, self.key), resource.mnemonic)

    @staticmethod
    def expression_for(resource, code):
        """The address a reference names the resource by: its HEAD row's, but with the id the release's revision has
        when that's another (code), so the reference reads as the release holds it"""
        mnemonic = str(resource.mnemonic)
        tail = f'/{mnemonic}/'
        if code == mnemonic or not resource.uri.endswith(tail):
            return resource.uri
        return resource.uri[:-len(tail)] + f'/{code}/'


class CollectionReference(models.Model):
    class Meta:
        db_table = 'collection_references'

    OPERATOR_EQUAL = '='
    OPERATOR_IN = 'in'
    OPERATOR_NOT_IN = 'not-in'
    ALLOWED_FILTER_OPS = [OPERATOR_EQUAL, OPERATOR_IN]

    _concepts = None
    _mappings = None
    _valueset_locks = None
    _value_set_versions = None
    _imports = None  # ValueSetImports, while an expansion evaluates it under FHIR's rules
    _evaluation = None
    # while a build that keeps versions apart evaluates it, that build's MemberVersions
    # (MemberVersions), and, for one with value sets and no system, the version it's evaluated in
    _member_versions = None
    _member_version = None
    # set when an expansion evaluates it as an include: why it added nothing, if so
    unresolved_reason = None
    # set when add_references refuses it: why
    add_errors = None
    original_expression = None

    # core
    id = models.BigAutoField(primary_key=True)
    expression = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_resolved_at = models.DateTimeField(default=timezone.now, null=True)
    reference_type = models.CharField(choices=REFERENCE_TYPE_CHOICES, default=CONCEPT_REFERENCE_TYPE, max_length=10)
    created_by = models.ForeignKey('users.UserProfile', null=True, blank=True, on_delete=models.SET_NULL)

    # FHIR specs
    filter = models.JSONField(null=True, blank=True)
    display = models.TextField(null=True, blank=True)
    # what a value set lists with its code besides the display: FHIR's designation and extension of include.concept
    concept_details = models.JSONField(null=True, blank=True)
    namespace = models.TextField(null=True, blank=True)
    code = models.CharField(null=True, blank=True, max_length=255)
    system = models.TextField(null=True, blank=True)
    version = models.CharField(null=True, blank=True, max_length=255)
    valueset = ArrayField(models.TextField(), null=True, blank=True)
    cascade = models.JSONField(null=True, blank=True)
    # Use transform set to TRANSFORM_TO_RESOURCE_VERSIONS to indicate using the latest version instead of HEAD
    # Applies to old style expression and FHIR ValueSets
    transform = models.CharField(null=True, blank=True, max_length=255)
    include = models.BooleanField(default=True)

    resource_version = models.CharField(null=True, blank=True, max_length=255)

    # associations
    concepts = models.ManyToManyField('concepts.Concept', related_name='references', through=ReferencedConcept)
    mappings = models.ManyToManyField('mappings.Mapping', related_name='references', through=ReferencedMapping)
    collection = models.ForeignKey('collections.Collection', related_name='references', on_delete=models.CASCADE)

    @staticmethod
    def get_static_references_criteria():
        return models.Q(
            models.Q(resource_version__isnull=False) |
            models.Q(resource_version__isnull=True, transform__isnull=False) |
            models.Q(resource_version__isnull=True, transform__isnull=True, code__isnull=False, version__isnull=False)
        )

    @property
    def resource_type(self):
        return COLLECTION_REFERENCE_TYPE

    @property
    def parent(self):
        return self.collection

    @property
    def can_compute_against_other_system_version(self):
        return (not self.system or not self.names_repo_version) and not self.resource_version

    @property
    def is_versionless_expression(self):
        return not self.names_repo_version and not self.resource_version

    def can_compute_against_system_version(self, system_version):
        result = False
        if self.can_compute_against_other_system_version and system_version:
            self_system_version = self.own_system_version
            if self_system_version:
                result = drop_version(self_system_version.uri) == drop_version(system_version.uri)
        return result

    def clone(self, **kwargs):
        return CollectionReference(
            expression=self.expression,
            reference_type=self.reference_type,
            created_by=self.created_by,
            filter=self.filter,
            display=self.display,
            concept_details=self.concept_details,
            namespace=self.namespace,
            code=self.code,
            system=self.system,
            version=self.version,
            valueset=self.valueset,
            cascade=self.cascade,
            transform=self.transform,
            include=self.include,
            resource_version=self.resource_version,
            **kwargs,
        )

    def build_expression(self):  # pylint: disable=too-many-branches
        if self.expression:
            if self.filter and self.evaluation.fhir_rules and self.is_valid_filter() and \
                    not self.expression_agrees_with_filter():
                # a supplied expression whose filter isn't its own (a copied one, changed): its path, with its filter
                return self.expression.split('?')[0] + '?' + (self.filter_to_querystring() or '')
            return self.expression

        expression = ''
        if self.system:
            is_canonical = is_canonical_uri(self.system)
            expression = self.system
            if self.version:
                expression += '|' + self.version if is_canonical else self.version
        elif self.valueset and isinstance(self.valueset, list):
            expression = self.valueset[0]  # pylint: disable=unsubscriptable-object

        is_canonical = is_canonical_uri(expression)
        if self.code or self.filter or not is_canonical:
            if self.is_concept:
                expression += 'concepts/' if expression.endswith('/') else '/concepts/'
            elif self.is_mapping:
                expression += 'mappings/' if expression.endswith('/') else '/mappings/'

            if expression:
                if self.code:
                    expression += self.code + '/'
                    if self.resource_version:
                        expression += self.resource_version + '/'
                elif self.filter:
                    querystring = self.filter_to_querystring()
                    if querystring:
                        expression += '?' + querystring
        return expression

    @property
    def concepts_count(self):
        return self.concepts.count()

    @property
    def mappings_count(self):
        return self.mappings.count()

    @cached_property
    def uri(self):
        return self.calculate_uri(self.collection)

    def calculate_uri(self, collection):
        uri = None
        if collection:
            uri = f'{collection.uri}references/{self.id}/'
        return uri

    def fetch_concepts(self, refetch=False):
        if not get(self, '_fetched') or refetch:
            self._concepts, self._mappings = self.get_concepts()
            self._fetched = True

    def fetch_mappings(self, refetch=False):
        if not get(self, '_fetched') or refetch:
            self._mappings = self.get_mappings()
            self._fetched = True

    def get_concepts(self, system_version=None):
        if self.cascade and self.evaluation.codes is not None:
            # a cascade starts from all the reference selects, through its value sets too: evaluated as if not
            # narrowed, then what it reaches is narrowed, in any case, since it may reach other sources
            with self.evaluation.narrowed_to(None):
                concept_queryset, mapping_queryset = self.get_concepts(system_version)
            return self.narrow_to_evaluation_codes(concept_queryset, None), mapping_queryset
        system_version = system_version or self.resolve_system_version
        concept_queryset = self.select_concepts(system_version)
        valueset_versions = self.resolve_valueset_versions
        mapping_queryset = Mapping.objects.none()

        if concept_queryset is None:
            return Concept.objects.none(), mapping_queryset

        selected_ids = None
        if self.cascade:
            if self.code and self.should_transform_to_latest_version():
                # the transform rewrites the reference to the concept it selected, not to one the cascade reaches
                selected_ids = list(concept_queryset.values_list('id', flat=True))
            concept_queryset, mapping_queryset = self._apply_cascade(
                concept_queryset, mapping_queryset, system_version, valueset_versions)
        if self.transform:
            concept_queryset, mapping_queryset = self._apply_transform(
                concept_queryset, mapping_queryset, system_version, selected_ids)

        if concept_queryset is None:
            concept_queryset = Concept.objects.none()

        return concept_queryset, mapping_queryset

    def select_concepts(self, system_version):
        """The concepts it selects in a system version and its value sets, by its code and filters, before a cascade
        or transform: those a cascade starts from. None when it selects nothing"""
        concept_queryset = self.get_resource_queryset_from_system_and_valueset('concepts', system_version)
        if concept_queryset is None or self.is_narrowed_away:
            return None
        if self.code:  # not narrowed away: kept, in any case (ExpansionEvaluation.narrowed_to)
            concept_queryset = self.filter_by_code(concept_queryset, system_version)
            if self.resource_version:
                concept_queryset = concept_queryset.filter(version=self.resource_version)
            elif concept_queryset.count() > 1:
                concept_queryset = Concept.objects.filter(id=concept_queryset.order_by('-id').first().id)
        else:
            concept_queryset = self.narrow_to_evaluation_codes(concept_queryset, system_version)
        if self.should_apply_filter():
            concept_queryset = self._apply_filters(concept_queryset, Concept, system_version)
        return concept_queryset

    def _apply_transform(self, concept_queryset, mapping_queryset, system_version, selected_ids=None):
        if self.should_transform_to_latest_version():
            concept_queryset = self._update_by_transform_to_latest_version(concept_queryset, Concept, selected_ids)
            mapping_queryset = self.transform_to_latest_version(mapping_queryset, Mapping)
        if self.should_transform_to_versioned() and not get(system_version, 'is_head'):  # For HEAD it will be versioned
            self.version = HEAD
            concept_queryset = Concept.objects.filter(
                id__in=concept_queryset.values_list('versioned_object_id', flat=True))
            mapping_queryset = Mapping.objects.filter(
                id__in=mapping_queryset.values_list('versioned_object_id', flat=True))

        return concept_queryset, mapping_queryset

    def _apply_cascade(self, concept_queryset, mapping_queryset, system_version, valueset_versions):
        cascade_params = self.get_concept_cascade_params(system_version or valueset_versions[0])
        concept_ids = set(concept_queryset.values_list('id', flat=True))
        mapping_ids = set(mapping_queryset.values_list('id', flat=True))

        for repo_version, start_ids in self._get_cascade_starts(concept_queryset, cascade_params['repo_version']):
            reached_concept_ids, reached_mapping_ids = Concept.cascade_from_each(
                start_ids, **{**cascade_params, 'repo_version': repo_version})
            concept_ids |= reached_concept_ids
            mapping_ids |= reached_mapping_ids

        return Concept.objects.filter(id__in=concept_ids), Mapping.objects.filter(id__in=mapping_ids)

    def _get_cascade_starts(self, concepts, repo_version):
        """[(a repo version, the ids of the concepts whose cascade walks it)]: of the rows selected of one concept,
        the first. One with no version to walk (_get_viewable_cascade_version) is left out: it adds only itself"""
        walk_versions = self.get_cascade_walk_versions(concepts, repo_version)
        viewable_by_version = {}
        traversed = set()
        starts = {}
        for concept_id, uri in concepts.values_list('id', 'uri'):
            concept_uri = drop_version(uri)
            if concept_uri in traversed:
                continue
            traversed.add(concept_uri)
            walked = self._get_viewable_cascade_version(walk_versions.get(concept_id), viewable_by_version)
            if walked:
                starts.setdefault((walked.__class__.__name__, walked.id), (walked, []))[1].append(concept_id)
        return list(starts.values())

    @staticmethod
    def get_cascade_walk_versions(concepts, repo_version):
        """{concept id: the repo version a cascade from it walks}: `repo_version` (the reference's system or value set
        version), or for a label (its cascade's source_version) the one source version with that label that holds the
        concept, read for all of them together. None for a concept no such version, or more than one, holds"""
        from core.sources.models import Source
        ids = list(concepts.values_list('id', flat=True))
        if not isinstance(repo_version, str):
            return dict.fromkeys(ids, repo_version or None)
        holders = {}
        held = Concept.sources.through.objects.filter(source__version=decode_string(repo_version))
        for batch in chunks(ids, Concept.CASCADE_BATCH_SIZE):
            for concept_id, source_id in held.filter(concept_id__in=batch).values_list('concept_id', 'source_id'):
                holders.setdefault(concept_id, []).append(source_id)
        versions = Source.objects.in_bulk({source_ids[0] for source_ids in holders.values()})
        return {
            concept_id: versions.get(source_ids[0]) if len(source_ids) == 1 else None
            for concept_id, source_ids in holders.items()}

    def _get_viewable_cascade_version(self, repo_version, viewable_by_version):
        """The repo version a cascade from a concept walks (get_cascade_walk_versions), if the reference's viewer can
        view it. Otherwise None: the walk adds only the concept, as for an unknown label"""
        if not repo_version:
            return None
        key = (repo_version.__class__.__name__, repo_version.id)
        if key not in viewable_by_version:
            viewable_by_version[key] = self.evaluation.can_view(repo_version, self)
        return repo_version if viewable_by_version[key] else None

    def get_mappings(self, system_version=None):
        queryset = self.get_resource_queryset_from_system_and_valueset('mappings', system_version)
        if queryset is None:
            return Mapping.objects.none()

        if self.code:
            queryset = queryset.filter(mnemonic=self.code)
            if self.resource_version:
                queryset = queryset.filter(version=self.resource_version)

        if self.should_apply_filter():
            queryset = self._apply_filters(queryset, Mapping)

        if self.should_transform_to_latest_version():
            queryset = self._update_by_transform_to_latest_version(queryset, Mapping)
        if queryset is None:
            queryset = Mapping.objects.none()
        return queryset

    def _update_by_transform_to_latest_version(self, queryset, klass, selected_ids=None):
        queryset = self.transform_to_latest_version(queryset, klass)
        if self.code:
            selected = queryset if selected_ids is None else self.transform_to_latest_version(
                klass.objects.filter(id__in=selected_ids), klass)
            resource = selected.first()
            if resource:
                self.version = get(resource.latest_source_version, 'version')
                self.resource_version = None
                if not self.version:
                    self.version = HEAD
                    self.resource_version = resource.version
                # self.resource_version = resource.version  # old
                self.expression = resource.uri
        return queryset

    @staticmethod
    def dedupe_by_expression(references, by_clause=False):
        """The last reference of each address and direction (include or exclude); by_clause, of each clause_key"""
        field = CollectionReference._meta.get_field('include')

        def read(reference):
            try:  # as the model reads it (1 is True), for what follows too, with or without full_clean
                reference.include = field.to_python(reference.include)
                return reference.include
            except ValidationError:  # refused by the reference's own validation, not here
                return str(reference.include)

        def key(reference):
            include = read(reference)
            return CollectionReference.clause_key(reference) if by_clause else (reference.expression, include)

        return list({key(reference): reference for reference in references}.values())

    @staticmethod
    def clause_key(reference):
        """What tells a FHIR compose's clauses apart besides their expression: including or excluding, and the value
        sets they intersect with"""
        return reference.expression, reference.include, tuple(reference.valueset or ())

    def __get_repo_and_resource_version(
            self, resource, is_intensional, locked_version=None, releases=None):
        """(repo version, resource version) a reference generated for the resource names: the locked version, else
        the version `releases` gives it, else the one the reference names"""
        if locked_version:
            is_head = locked_version.is_head
            name = CascadeReleases.name_in_a_version(locked_version.version)
            return name, resource.version if is_intensional and is_head else None
        repo_version = releases.name_for(resource) if releases else self.version
        return repo_version, resource.version if is_intensional and repo_version == HEAD else None

    def __generate_references_for_type(self, queryset, resource_type, locked_version=None, releases=None):
        references = []
        is_intensional = self.is_static_transform

        for resource in queryset:
            repo_version, resource_version = self.__get_repo_and_resource_version(
                resource, is_intensional, locked_version, releases)

            code = releases.code_for(resource, repo_version, resource_type) if releases else resource.mnemonic
            references.append(CollectionReference(
                expression=releases.expression_for(resource, code) if releases else resource.uri,
                reference_type=resource_type,
                code=encode_string(code, safe='') if resource_type == 'concepts' else code,
                collection_id=self.collection_id,
                created_by=self.created_by,
                resource_version=resource_version,
                system=self.system,
                namespace=self.namespace,
                version=repo_version
            ).default_to(self.evaluation))  # one default shared with the reference it comes from
        return references

    def generate_references(self):
        references = []

        if self.should_generate_multiple_references():
            # read before get_concepts, whose transform rewrites version (to HEAD, or the resource's latest release)
            is_versionless = not self.version
            releases = CascadeReleases(self)
            concepts, mappings = self.get_concepts()
            locked_version = self.get_locked_transform_version(is_versionless)
            for resource_type, resources in (('concepts', concepts), ('mappings', mappings)):
                releases.read_held(resources, resource_type == 'mappings')
                references += self.__generate_references_for_type(resources, resource_type, locked_version, releases)
        else:
            references.append(self)
        return references

    def get_locked_transform_version(self, is_versionless):
        """The locked source version a cascade-and-transform reference named without a version resolved to, or the one
        a version parameter decides (version_rule)"""
        system_version = self.resolve_system_version
        if self.version_rule:
            return system_version
        if is_versionless and system_version and system_version.id in [
                locked.id for locked in self.get_locked_system_versions(system_version)]:
            return system_version
        return None

    def should_generate_multiple_references(self):
        return self.include and self.cascade and self.transform and self.code

    @staticmethod
    def transform_to_latest_version(queryset, klass):
        ids = []
        resources = klass.objects.filter(id__in=queryset.values_list('id', flat=True))
        for resource in resources.filter(id=F('versioned_object_id')):
            ids.append(resource.get_latest_version().id)
        if ids:
            queryset = resources.exclude(id=F('versioned_object_id')) | klass.objects.filter(id__in=ids)

        return queryset

    def should_transform_to_latest_version(self):
        return not self.resource_version and self.is_static_transform

    @property
    def makes_head_rows(self):
        """Whether the build makes HEAD's own concepts and mappings (each its versioned object) its members when it
        resolves to HEAD: not when it names a resource version (applied only with a code), nor when it turns its
        members into resource versions"""
        return not (self.code and self.resource_version) and not self.should_transform_to_latest_version()

    def should_transform_to_versioned(self):
        return not self.resource_version and self.is_extensional_transform

    def should_apply_filter(self):
        return not self.code and self.filter

    def get_concept_cascade_params(self, system_version=None):
        is_dict = isinstance(self.cascade, dict)
        method = get(self.cascade, 'method') if is_dict and 'method' in self.cascade else self.cascade or ''
        cascade_params = {
            'repo_version': get(self.cascade, 'source_version') or system_version or self.version or HEAD,
            'source_mappings': method.lower() == SOURCE_MAPPINGS,
            'source_to_concepts': method.lower() == SOURCE_TO_CONCEPTS,
            'cascade_levels': 1 if self.cascade == method else get(self.cascade, 'cascade_levels', ALL),
        }
        if is_dict:
            for attr in ['cascade_mappings', 'cascade_hierarchy', 'reverse', 'max_results', 'include_retired',
                         'reverse', 'omit_if_exists_in']:
                if attr in self.cascade:
                    cascade_params[attr] = get(self.cascade, attr)
            omit_if_exists_in = cascade_params.get('omit_if_exists_in')
            if omit_if_exists_in:
                # a repo its viewer can't view is ignored, as if the expression didn't resolve
                repo, _ = ConceptContainerModel.resolve_expression_to_version(omit_if_exists_in)
                if get(repo, 'id') and not self.evaluation.can_view(repo, self):
                    cascade_params.pop('omit_if_exists_in')
            map_types = get(self.cascade, 'map_types', None)
            exclude_map_types = get(self.cascade, 'exclude_map_types', None)
            return_map_types = get(self.cascade, 'return_map_types', None)
            cascade_params['map_types'] = map_types
            cascade_params['exclude_map_types'] = exclude_map_types
            cascade_params['return_map_types'] = return_map_types
        if get(self, '_async'):
            cascade_params['max_results'] = None
        return cascade_params

    def has_param_in_filter(self, param, expected_values):
        """Whether the filter sets the search option `param`, in either spelling, to one of `expected_values`: its last
        value, as the search API reads a repeated parameter"""
        modifier = self.get_search_modifier(param)
        if not modifier:
            return False
        values = [
            value for filter_def in self.filter or []  # pylint:disable=not-an-iterable
            if self.get_search_modifier(filter_def.get('property')) == modifier
            for value in self.get_filter_values(filter_def)]
        return bool(values) and values[-1] in expected_values

    def _apply_search(self, search, val, document):
        criterion = self._get_search_criterion(val, document)
        return search.query(criterion) if criterion is not None else search

    def _get_search_criterion(self, val, document):
        """What a `q` value matches, with the filter's search options applied as the search API applies them: exact
        matches, or wildcard matches too when excludeWildcard is false, or fuzzy matches too when excludeFuzzy is
        false (a reference matches exactly unless its filter says otherwise); searchMapCodes false leaves out map
        codes. A filter with search options came from a search URL, so its text is read as the search API reads its
        own (trimmed, quotes dropped), as are wildcard and fuzzy matches; a `q` alone is matched as it is. With
        REFERENCE_SEARCH_OPTIONS_TOGGLE off, or no search option, as before"""
        if not (self.has_search_option() and self.is_search_options_on()):
            return self._get_search_criterion_as_before(val, document)
        text = str(val).strip().replace('"', '').replace("'", '')
        include_wildcard = self.has_param_in_filter(EXCLUDE_WILDCARD_SEARCH_PARAM, FALSEY)
        include_fuzzy = self.has_param_in_filter(EXCLUDE_FUZZY_SEARCH_PARAM, FALSEY)
        exclude_search_map_codes = self.has_param_in_filter(SEARCH_MAP_CODES_PARAM, FALSEY)

        def clean_fields(_fields):
            if exclude_search_map_codes:
                return {key: value for key, value in _fields.items() if not key.endswith('map_codes')}
            return _fields

        criteria = [CustomESSearch.get_exact_match_criterion(
            text, document.get_match_phrase_attrs(), clean_fields(document.get_exact_match_attrs()))]
        if include_wildcard:
            criteria.append(CustomESSearch.get_wildcard_match_criterion(
                CustomESSearch.get_search_string(text), clean_fields(document.get_wildcard_search_attrs())))
        if include_fuzzy:
            criteria.append(CustomESSearch.get_fuzzy_match_criterion(
                CustomESSearch.get_search_string(text, decode=False), document.get_fuzzy_search_attrs(), 10000, 2))
        criterion = None
        for _criterion in compact(criteria):
            criterion = _criterion if criterion is None else criterion | _criterion
        return criterion

    def _get_search_criterion_as_before(self, val, document):
        """_get_search_criterion with REFERENCE_SEARCH_OPTIONS_TOGGLE off: an option read in the search API's spelling
        (any case), the text as it is, the matches AND-ed"""
        def has_param(param):
            return any(
                filter_def['property'].lower() == param.lower() and filter_def['value'] in FALSEY
                for filter_def in self.filter)  # pylint:disable=not-an-iterable

        include_wildcard = has_param(EXCLUDE_WILDCARD_SEARCH_PARAM)
        include_fuzzy = has_param(EXCLUDE_FUZZY_SEARCH_PARAM)
        exclude_search_map_codes = has_param(SEARCH_MAP_CODES_PARAM)

        def clean_fields(_fields):
            if exclude_search_map_codes:
                return {key: value for key, value in _fields.items() if not key.endswith('map_codes')}
            return _fields

        criteria = [CustomESSearch.get_exact_match_criterion(
            val, document.get_match_phrase_attrs(), clean_fields(document.get_exact_match_attrs())
        )]
        if include_wildcard:
            criteria.append(
                CustomESSearch.get_wildcard_match_criterion(val, clean_fields(document.get_wildcard_search_attrs())))
        if include_fuzzy:
            criteria.append(CustomESSearch.get_fuzzy_match_criterion(val, document.get_fuzzy_search_attrs(), 10000, 2))
        criterion = None
        for _criterion in compact(criteria):
            criterion = _criterion if criterion is None else criterion & _criterion
        return criterion

    # a pasted search URL's search options: with REFERENCE_SEARCH_OPTIONS_TOGGLE on, they change how `q` matches, or
    # what each result shows, never which field a filter matches, so a filter of search options alone selects what a
    # reference with no filter selects, retired content included, as references did before Jul 2025
    SEARCH_MODIFIER_FILTER_PROPERTIES = (
        'exactMatch', EXCLUDE_WILDCARD_SEARCH_PARAM, EXCLUDE_FUZZY_SEARCH_PARAM, SEARCH_MAP_CODES_PARAM,
        INCLUDE_SEARCH_META_PARAM, VERBOSE_PARAM)

    # a pasted search URL's parameters that aren't filters (paging, sorting, what each result shows): set aside
    NON_FILTER_SEARCH_PARAMS = (
        'page', LIMIT_PARAM, OFFSET_PARAM, 'sortAsc', 'sortDesc', FACETS_ONLY, BRIEF_PARAM, RAW_PARAM,
        INCLUDE_RETIRED_PARAM, INCLUDE_MAPPINGS_PARAM, INCLUDE_INVERSE_MAPPINGS_PARAM, INCLUDE_EXTRAS_PARAM)

    @classmethod
    def get_search_modifier(cls, prop):
        """The search option a filter property names, as the search API spells it or snake_cased (excludeWildcard,
        exclude_wildcard: older references store some so), else None"""
        return next((modifier for modifier in cls.SEARCH_MODIFIER_FILTER_PROPERTIES
                     if prop in (modifier, to_snake_case(modifier))), None)

    def has_search_option(self):
        """Whether any filter entry names a search option, in either spelling"""
        return any(
            self.get_search_modifier(filter_def.get('property'))
            for filter_def in self.filter or [])  # pylint:disable=not-an-iterable

    def is_search_option_property(self, prop):
        """A property OCL's own filters read as a search option: one get_search_modifier names, or exact_match in
        any case"""
        return bool(prop) and bool(self.get_search_modifier(prop) or to_snake_case(prop) == 'exact_match')

    def ignores_code_case(self, version):
        """Under FHIR's rules, a concept's code is matched ignoring case in a source that says it isn't case-sensitive
        (when it has no exact match)"""
        return not self.is_mapping and self.evaluation.fhir_rules and database_filters.codes_ignore_case(version)

    def narrow_to_evaluation_codes(self, concept_queryset, system_version):
        """
        The concepts with one of the codes its evaluation is narrowed to (ExpansionEvaluation.narrowed_to); all of them
        when it isn't narrowed. Ignoring case as ignores_code_case says, else in any case: with no source version to
        say (a reference to value sets alone, or what a cascade reaches, whose concepts may come from several), and for
        an exclusion, which may remove a member another version of its source kept ignoring case.
        """
        codes = self.evaluation.codes
        if codes is None:
            return concept_queryset
        if system_version is None or not self.include or self.ignores_code_case(system_version):
            return concept_queryset.filter(In(Lower('mnemonic'), {code.lower() for code in codes}))
        return concept_queryset.filter(mnemonic__in=codes)

    @property
    def is_narrowed_away(self):
        """Whether its evaluation is narrowed away from its own code (ExpansionEvaluation.keeps_code): it then selects
        nothing, and isn't unresolved for that"""
        return bool(self.code) and not self.is_mapping and not self.evaluation.keeps_code(decode_string(self.code))

    def filter_by_code(self, concept_queryset, system_version):
        """Its concepts with its code: exactly, else, as ignores_code_case says, ignoring case"""
        code = decode_string(self.code)
        matched = concept_queryset.filter(mnemonic=code)
        if self.ignores_code_case(system_version) and not matched.exists():
            return concept_queryset.filter(mnemonic__iexact=code)
        return matched

    @property
    def filters_in_database(self):
        """Its filter entries are matched in the database (core.collections.filters), as FHIR's rules need: on a
        reference to concepts evaluated under them. Otherwise through the search index, as OCL always has"""
        return bool(self.filter) and self.is_concept and self.evaluation.fhir_rules

    def is_search_filter_property(self, prop):
        """A property matched through the search index even under FHIR's rules: a text search, or a field of the
        index's own (a text or relation field) that isn't matched in the database"""
        return prop == 'q' or (prop in Concept.es_fields and prop not in database_filters.DATABASE_FIELDS)

    # the repo versions a build evaluates it in (None outside a build): whether a filter names a property the source
    # declares is read in these too, besides its own resolution
    filter_versions = None

    def get_declared_filter_properties(self, versions=None):
        """The codes of the properties the sources of `versions` declare, those its viewer can view, and those the
        supplements in use there declare (get_filter_supplements); by default, of its own version and the versions it's
        evaluated in (filter_versions), as reported"""
        if versions is None:
            versions = [self.resolve_system_version, *(self.filter_versions or ())]
        cache = self.__dict__.setdefault('_declared_filter_properties', {})
        declared = set()
        for version in versions:
            if version is not None:
                key = (version.id, self.evaluation.viewer_key(self))
                if key not in cache:
                    cache[key] = database_filters.declared_properties(
                        version) if self.evaluation.can_view(version, self) else set()
                declared |= cache[key] | set(self.get_filter_supplements(version))
        return declared

    def get_filter_supplements(self, version):
        """
        Under FHIR's rules, the supplements in use where it's evaluated in a code system version
        (ExpansionEvaluation.supplements_for, for its collection version), by each property they declare: {property:
        [SupplementUse]}, those the version's viewer can view. A filter on one reads their values too
        (apply_database_filter). Nothing under OCL's own rules, for a mapping reference, or with no supplement in use.
        """
        if version is None or self.is_mapping or not self.evaluation.fhir_rules or \
                not self.evaluation.can_view(version, self):
            return {}
        cache = self.__dict__.setdefault('_filter_supplements', {})  # by evaluation too: each names its own
        key = (self.evaluation, version.id, self.evaluation.viewer_key(self))
        if key not in cache:
            found = {}
            for use in self.evaluation.supplements_for(version, self.collection if self.collection_id else None):
                for prop in database_filters.declared_properties(use.version):
                    found.setdefault(prop, []).append(use)
            cache[key] = found
        return cache[key]

    @staticmethod
    def is_declared_filter_property(prop, declared):
        """A property filtered as declared: one the source declares, but q (a search) and a concept's code"""
        return bool(prop) and prop != 'q' and prop not in database_filters.CODE_PROPERTIES and prop in declared

    def get_database_filter_property(  # pylint: disable=too-many-return-statements,too-many-branches
            self, filter_def, versions=None):
        """get_filter_clause_property under FHIR's rules: (the property, why it can't be applied). A property the
        source of `versions` declares (get_declared_filter_properties) is read as declared, whatever OCL's own fields
        and search parameters are named, but q"""
        prop, operator, value = filter_def.get('property'), filter_def.get('op'), filter_def.get('value')
        is_declared = self.is_declared_filter_property(prop, self.get_declared_filter_properties(versions))
        if not is_declared and (prop in self.NON_FILTER_SEARCH_PARAMS or self.is_search_option_property(prop)):
            # a search option or a pasted parameter: read as without FHIR's rules, REFERENCE_SEARCH_OPTIONS_TOGGLE and
            # all, so a field it's matched as goes through the search index (_apply_database_filters)
            index_prop = self.get_index_filter_clause_property(filter_def)
            if index_prop is False:
                return prop, ' '.join(self.get_index_filter_errors(filter_def))
            return index_prop, None
        if not is_declared and prop and prop not in Concept.es_fields and to_snake_case(prop) in {
                *Concept.es_fields, *database_filters.DATABASE_FIELDS}:
            prop = to_snake_case(prop)
        if not is_declared and self.is_search_filter_property(prop):  # as the search index has always applied them
            if operator not in self.ALLOWED_FILTER_OPS:
                return prop, (f"Filter op '{operator}' is not supported for property '{prop}'. "
                              f"Use one of: {', '.join(self.ALLOWED_FILTER_OPS)}.")
            if not self.get_filter_values(filter_def):
                return prop, f"Filter op 'in' for property '{prop}' has no values."
            return prop, None
        if prop in database_filters.CODE_PROPERTIES:
            allowed = database_filters.CODE_OPS
        elif is_declared or (prop and database_filters.is_property(prop)):
            allowed = database_filters.PROPERTY_OPS
        else:
            return prop, f"Filter property '{prop}' is not supported."
        if operator not in allowed:
            return prop, (
                f"Filter op '{operator}' is not supported for property '{prop}'. Use one of: {', '.join(allowed)}.")
        if not self.get_filter_values(filter_def) or not value:
            return prop, f"Filter op '{operator}' for property '{prop}' has no value."
        if operator == database_filters.OP_EXISTS and value not in database_filters.BOOLEAN_TEXTS:
            return prop, f"Filter op 'exists' for property '{prop}' takes true or false, not '{value}'."
        if operator == database_filters.OP_REGEX:
            try:
                database_filters.compile_regex(value)
            except database_filters.FilterRegexError as error:
                return prop, f"Filter regex '{value}' for property '{prop}' can't be run: {error}."
        return prop, None

    def get_filter_clause_property(self, filter_def, versions=None):
        """The property a filter entry matches on; None for a search option (exact_match, verbose and the like) or
        a parameter set aside; False for one that can't be applied: a property not allowed, or an op not allowed.
        Under FHIR's rules, as get_database_filter_property reads it, else as get_index_filter_clause_property"""
        if self.filters_in_database:
            prop, error = self.get_database_filter_property(filter_def, versions)
            return False if error else prop
        return self.get_index_filter_clause_property(filter_def)

    def get_index_filter_clause_property(self, filter_def):
        """get_filter_clause_property through the search index, as OCL always has:
        the property a filter entry matches on; None for a search modifier (exact_match, verbose and the like) or
        a parameter set aside; False for one that can't be applied: a property not allowed, or an op not allowed.
        With REFERENCE_SEARCH_OPTIONS_TOGGLE on, every search option is set aside, in either spelling (applied to
        `q`); with it off, excludeWildcard and the like are matched as fields, as before"""
        prop = filter_def.get('property')
        if filter_def.get('op') not in self.ALLOWED_FILTER_OPS or (
                filter_def.get('op') == self.OPERATOR_IN and not self.get_filter_values(filter_def)):
            return False
        if prop in self.NON_FILTER_SEARCH_PARAMS or (self.get_search_modifier(prop) and self.is_search_options_on()):
            return None
        is_modifier = bool(prop) and (
            to_snake_case(prop) == 'exact_match' or prop in self.SEARCH_MODIFIER_FILTER_PROPERTIES)
        if is_modifier and not self.get_search_modifier(prop) and self.is_search_options_on():
            return False  # another spelling of exactMatch (ExactMatch): only the two spellings count
        if is_modifier or not prop or (
                not prop.startswith('extras.') and prop not in self.get_allowed_filter_properties()):
            if prop and prop in self.get_allowed_filter_properties_but_need_case_switch():
                prop = to_snake_case(prop)
            else:
                return None if is_modifier else False
        return prop

    def get_filter_errors(self):
        """Why each filter entry that can't be applied can't be, for a reference being saved. A reference to a
        code never applies its filter, so it has none"""
        if not self.should_apply_filter() or not self.is_valid_filter():
            return []
        if self.filters_in_database:
            return compact([
                self.get_database_filter_property(filter_def)[1] for filter_def in self.filter])  # pylint: disable=not-an-iterable
        return [
            error for filter_def in self.filter  # pylint: disable=not-an-iterable
            for error in self.get_index_filter_errors(filter_def)]

    def get_index_filter_errors(self, filter_def):
        """Why a filter entry get_index_filter_clause_property can't apply can't be applied; none if it can"""
        if self.get_index_filter_clause_property(filter_def) is not False:
            return []
        errors = []
        prop, operator = filter_def.get('property'), filter_def.get('op')
        is_known_property = prop and (
            prop.startswith('extras.') or prop in self.SEARCH_MODIFIER_FILTER_PROPERTIES or
            prop in self.get_allowed_filter_properties() or
            prop in self.get_allowed_filter_properties_but_need_case_switch())
        if not is_known_property:
            errors.append(f"Filter property '{prop}' is not supported.")
        if operator not in self.ALLOWED_FILTER_OPS:
            errors.append(
                f"Filter op '{operator}' is not supported for property '{prop}'. "
                f"Use one of: {', '.join(self.ALLOWED_FILTER_OPS)}.")
        elif is_known_property:
            errors.append(f"Filter op 'in' for property '{prop}' has no values.")
        return errors

    def get_filter_values(self, filter_def):
        value = filter_def.get('value')
        if filter_def.get('op') in (self.OPERATOR_IN, self.OPERATOR_NOT_IN):
            if value is None:
                return []
            values = value if isinstance(value, list) else str(value).split(',')
            return compact([str(val).strip() for val in values])
        return [value]

    def _apply_filters(  # pylint: disable=too-many-locals,too-many-return-statements
            self, queryset, resource_klass, system_version=None):
        if self.filters_in_database:
            return self._apply_database_filters(queryset, system_version)
        if self.filter:
            pks = []
            document = resource_klass.get_search_document()
            search = document.search()
            has_unapplied = False
            is_searched = False
            for filter_def in self.filter:  # pylint: disable=not-an-iterable
                prop = self.get_filter_clause_property(filter_def)
                if not prop:
                    has_unapplied = has_unapplied or prop is False
                    continue
                values = self.get_filter_values(filter_def)
                if prop == 'q':
                    criteria = compact([self._get_search_criterion(val, document) for val in values])
                    if criteria:
                        search = search.query(Q('bool', should=criteria, minimum_should_match=1))
                        is_searched = True
                else:
                    field = prop if prop.startswith('extras.') else to_snake_case(prop)
                    search = search.filter(Q('bool', should=[
                        Q('match', **{field: val}) for val in values], minimum_should_match=1))
                    is_searched = True
            if has_unapplied:
                return resource_klass.objects.none()  # an entry it can't apply never leaves the others to widen it
            if not is_searched and self.has_search_option() and self.is_search_options_on():
                return queryset  # search options alone: all it has, as with no filter, indexed or not
            for ids in id_batches(queryset, 500):
                # iterating on queryset because ES has max_clause limit default to 1024
                pks += es_to_pks(es_id_in(search, ids).params(request_timeout=ES_REQUEST_TIMEOUT_ASYNC), len(ids))
            if pks:
                resource_versions = resource_klass.objects.filter(id__in=set(pks))
                if self.version or self.valueset or self.is_static_transform or \
                        self.is_intensional_resource_versions_on():
                    return resource_versions
                return resource_klass.objects.filter(
                    id__in=resource_versions.values_list('versioned_object_id', flat=True))
            return resource_klass.objects.none()

        return queryset

    def _apply_database_filters(self, queryset, system_version):
        """_apply_filters under FHIR's rules: each entry matched in the database (core.collections.filters), but a
        text search and the index's own fields, which go through the search index as before. A hierarchy is walked
        in the version evaluated, if its viewer can view it, else in the first value set it names"""
        if not self.is_valid_filter():
            return Concept.objects.none()  # a filter saved without its schema checked selects nothing
        walk_version = system_version if system_version and self.evaluation.can_view(
            system_version, self) else get(self.resolve_valueset_versions, '0')
        versions = [system_version or self.resolve_system_version]  # what the version evaluated declares, alone
        declared = self.get_declared_filter_properties(versions)
        search_entries = []
        for filter_def in self.filter:  # pylint: disable=not-an-iterable
            prop = self.get_filter_clause_property(filter_def, versions)
            if prop is False:
                return Concept.objects.none()  # an entry it can't apply never leaves the others to widen it
            if prop is None:
                continue
            # a search option matched as a field, as without FHIR's rules, whatever its field is named
            is_option = self.is_search_option_property(filter_def['property']) and not \
                self.is_declared_filter_property(filter_def['property'], declared)
            is_declared = not is_option and self.is_declared_filter_property(prop, declared)
            if is_option or (not is_declared and self.is_search_filter_property(prop)):
                search_entries.append((prop, self.get_filter_values(filter_def)))
            elif filter_def['op'] in database_filters.HIERARCHY_OPS and not walk_version:
                return Concept.objects.none()
            else:
                queryset = self.apply_database_filter(
                    queryset, prop, filter_def, walk_version, is_declared,
                    self.get_filter_supplements(versions[0]).get(prop) if is_declared else None)
        ids = self._search_ids(queryset, search_entries) if search_entries else queryset.values('id')
        if self.version or self.valueset or self.is_static_transform or self.is_intensional_resource_versions_on():
            return Concept.objects.filter(id__in=ids)
        return Concept.objects.filter(id__in=Concept.objects.filter(id__in=ids).values('versioned_object_id'))

    def apply_database_filter(  # pylint: disable=too-many-arguments
            self, queryset, prop, filter_def, version, declared, uses=None):
        """
        One filter entry matched in the database (core.collections.filters). On a property supplements in use declare
        (`uses`, get_filter_supplements), their values for a code count with the code system's own, as a merged concept
        has them: =, in, exists true and regex select a concept when either meets them; not-in and exists false keep
        one when neither has such a value. A supplement's values are those of its newest concept row of the same code,
        matched in any form OCL stores a code in (spellings), as the code system compares codes, as the merged concept
        has them (core.sources.supplements.merge).
        """
        operator, value = filter_def['op'], filter_def['value']

        def select(also=None):
            return database_filters.DatabaseFilter(
                prop, operator, value, self, version, declared=declared, also=also).apply(queryset)
        if not uses:
            return select()
        excluding = operator == database_filters.OP_NOT_IN or (
            operator == database_filters.OP_EXISTS and value == 'false')
        met = (operator, value)  # what a supplement's value meets for the concept to be selected, or left out
        if operator == database_filters.OP_NOT_IN:
            met = (database_filters.OP_IN, value)
        elif excluding:
            met = (operator, 'true')
        by_code = self.supplemented_codes(prop, *met, uses, database_filters.codes_ignore_case(version))
        return select().exclude(by_code) if excluding else select(also=by_code)

    def supplemented_codes(self, prop, operator, value, uses, ignore_case):  # pylint: disable=too-many-arguments
        """A Q for the concepts whose code a supplement in use (`uses`) gives a value that meets the filter entry:
        its newest row of the code, matched in any form OCL stores a code in (spellings)"""
        codes = set()
        for use in uses:
            codes |= set(database_filters.DatabaseFilter(prop, operator, value, self, use.version, declared=True).apply(
                self.newest_rows(supplement_concepts_of(use.version), ignore_case)).values_list('mnemonic', flat=True))
        forms = set(holdable([form for code in codes for form in spellings(code)]))  # none with a NUL
        return models.Q(In(Lower('mnemonic'), {form.lower() for form in forms})) if ignore_case else models.Q(
            mnemonic__in=forms)

    @staticmethod
    def newest_rows(concepts, ignore_case=False):
        """Of concept rows, the newest of each code (ignoring case, when asked)"""
        latest = concepts.annotate(key=Lower('mnemonic') if ignore_case else F('mnemonic')).values('key').annotate(
            latest=Max('id')).values('latest')
        return concepts.filter(id__in=latest)

    def _search_ids(self, queryset, search_entries):
        """The ids of the queryset's concepts the search index finds for the (property, values) entries, a text search
        or a match on one of its fields, as _apply_filters searches it"""
        document = Concept.get_search_document()
        search = document.search()
        for prop, values in search_entries:
            if prop == 'q':
                criteria = compact([self._get_search_criterion(val, document) for val in values])
                if criteria:
                    search = search.query(Q('bool', should=criteria, minimum_should_match=1))
            else:
                search = search.filter(Q('bool', should=[
                    Q('match', **{prop: val}) for val in values], minimum_should_match=1))
        ids = []
        for batch in id_batches(queryset, 500):
            ids += es_to_pks(es_id_in(search, batch).params(request_timeout=ES_REQUEST_TIMEOUT_ASYNC), len(batch))
        return ids

    # returns intersection of system and valueset resources considering its viewer's permissions
    def get_system_queryset(self, resource_relation, system_version):
        """What it selects from in its system's version, if its viewer can view that version; else None"""
        if not system_version or not self.evaluation.can_view(system_version, self):
            return None
        queryset = get(system_version, resource_relation).filter()
        if system_version.is_head and not self.resource_version:
            queryset = queryset.filter(
                is_latest_version=True
            ) if self.is_static_transform else queryset.filter(id=F('versioned_object_id'))
        return queryset

    def get_resource_queryset_from_system_and_valueset(self, resource_relation, system_version=None):
        system_version = system_version or self.resolve_system_version
        if self._member_versions is not None and self.valueset and resource_relation == 'concepts' and (
                system_version or self._member_version):
            # value sets hold concepts in a version, under FHIR's rules (MemberVersions)
            return self._member_versions.candidates(self, system_version, self._member_version)
        valueset_versions = self.resolve_valueset_versions
        if self.system and system_version and not self.evaluation.can_view(system_version, self):
            return None  # a system it names that its viewer can't view selects nothing, never its value sets alone
        queryset = self.get_system_queryset(resource_relation, system_version)
        if queryset is None and self.filter_versions is None and self.version_rule:
            # outside a build, a parameter naming no version that exists, or is viewable, never widens it to its value
            # sets
            return None

        if self.unapplied_valuesets:
            return None  # a value set that can't narrow the reference never widens it to the whole system
        for valueset in valueset_versions:
            rel = get(self.valueset_expansions[valueset.id], resource_relation)
            if queryset is None:
                queryset = rel.all()
            else:
                queryset &= rel.all()

        return queryset

    @property
    def is_static_transform(self):
        return self.transform and self.transform.lower() == TRANSFORM_TO_RESOURCE_VERSIONS

    @property
    def is_extensional_transform(self):
        return self.transform and self.transform.lower() == TRANSFORM_TO_EXTENSIONAL

    @cached_property
    def version_rule(self):
        """Outside a build, the version parameter that decides its version: that of its collection's default expansion a
        build would apply (VersionRules.rule_for). None: none does, or FHIR's rules are off"""
        rules = self.collection.version_rules if self.system and self.collection_id else None
        return rules.rule_for(self) if rules else None

    @property
    def resolve_system_version(self):
        """The version of its code system it's evaluated in outside a build, as a build of its collection's default
        expansion would give it: the one a version parameter decides, a wildcard's pin, else its own"""
        if self.version_rule:
            return self.version_rule.version
        pins = self.collection.wildcard_pins if self.collection_id and self.names_wildcard_version else None
        pinned = pins.get(self.system_repository) if pins else None
        return self.get_kept_wildcard_version(pinned[1]) if pinned else self.own_system_version

    @cached_property
    def own_system_version(self):
        """The version of its code system it names, else the one its collection's default expansion locked, else its
        latest release, else HEAD, whatever the version parameters"""
        version = self.resolve_expression_system_version
        if not version:
            return version
        locked_versions = self.get_locked_system_versions(version)
        if self.should_resolve_to_repo_version_with_resource_version():
            return self.find_repo_version_with_resource_version(version, locked_versions) or version
        if locked_versions and not self.resource_version and not self.names_repo_version:
            return locked_versions[0]
        return version

    def get_locked_system_versions(self, version):
        if not self.collection_id:
            return []
        return [
            locked for locked in self.collection.locked_source_versions
            if drop_version(locked.uri) == drop_version(version.uri)
        ]

    @cached_property
    def resolution_namespace(self):
        """Its own namespace, else its collection owner's, as the URL registries resolve within an owner"""
        if self.namespace or not self.collection_id:
            return self.namespace
        return Expansion.get_system_version_namespace(self.collection.parent_url)

    @cached_property
    def resolve_expression_system_version(self):
        if self.system:
            from core.sources.models import Source
            url, version = ExpansionEvaluation.split_version(self.system, self.version)
            version, _ = self.evaluation.resolve(Source, url, self.resolution_namespace, version)
            if version.id:
                return version
        return None

    @property
    def system_repository(self):
        """The repository its system names, whatever version it asks for (VersionedModel.repository_key; None when
        there's none): what an expansion's version parameters apply by"""
        version = self.resolve_expression_system_version
        if version:
            return version.repository_key
        if not self.system:
            return None
        from core.sources.models import Source
        return self.evaluation.repository_of(Source, self.system, self.resolution_namespace)

    @property
    def names_wildcard_version(self):
        """Whether it names its code system's version by a wildcard (is_version_wildcard), which only FHIR's rules
        read as naming versions"""
        _, version = ExpansionEvaluation.split_version(self.system, self.version)
        return bool(self.system) and not self.resource_version and is_version_wildcard(decode_string(version or ''))

    def get_kept_wildcard_version(self, versions):
        """Of `versions`, those an expansion built with lock keeps for its wildcard references, in its code system: one
        named exactly as its wildcard is written, as the resolver finds a version by its name, else the newest release
        its wildcard names (by the declared version algorithm, else the most recently created); None if none. A version
        named so after the lock was built isn't one it keeps"""
        _, spec = ExpansionEvaluation.split_version(self.system, self.version)
        spec, repository = decode_string(spec or ''), self.system_repository
        held = [version for version in versions if version.repository_key == repository]
        exact = next((version for version in held if version.version == spec), None)
        if exact:
            return exact
        named = [version for version in held if version.released and version_matches(spec, version.version)]
        algorithm = named[0].declared_version_algorithm if named else None
        if algorithm:
            chosen = newest_version([version.version for version in named], algorithm)
            return next(version for version in named if version.version == chosen)
        return max(named, key=lambda version: (version.created_at, version.id)) if named else None

    @property
    def evaluation(self):
        """The ExpansionEvaluation it's evaluated under: the one an expansion set, else the default"""
        if self._evaluation is None:
            self._evaluation = ExpansionEvaluation()
        return self._evaluation

    @property
    def viewer(self):
        """Who what it finds must be viewable by: its evaluator, or the caller of a request-time evaluation"""
        return self.evaluation.viewer(self)

    def may_hold_creator_results(self, system_versions):
        """Whether its saved results may be what its creator could view, as OCL evaluated references before it asked
        their collection's owner: the two view a version it reaches differently (its system's, its value sets', a
        cascade's omit_if_exists_in and walk versions). An auto-generated expansion, which reads saved results,
        evaluates it again"""
        evaluation = self.evaluation
        creator_key = (USER_OBJECT_TYPE, self.created_by_id) if self.created_by_id else None
        if evaluation.viewer_key(self) == creator_key:
            return False
        versions = [*system_versions, *self.resolve_valueset_versions]
        cascade = self.cascade if isinstance(self.cascade, dict) else {}
        if cascade.get('omit_if_exists_in'):
            versions.append(ConceptContainerModel.resolve_expression_to_version(cascade['omit_if_exists_in'])[0])
        if self.views_otherwise(versions):
            return True
        if not cascade.get('source_version'):
            return False
        # the versions its cascade walks, read only once both view where it starts alike: one per concept it starts
        # from, as the cascade picks it (get_cascade_walk_versions), from what get_concepts selects for a cascade
        walked = set()
        with evaluation.narrowed_to(None):
            for system_version in system_versions or [self.resolve_system_version]:
                concepts = self.select_concepts(system_version)
                if concepts is not None:
                    walked |= set(self.get_cascade_walk_versions(concepts, cascade['source_version']).values())
        return self.views_otherwise(walked)

    def views_otherwise(self, versions):
        """Whether its creator and its viewer (viewer()) view any of these versions differently"""
        evaluation = self.evaluation
        return any(
            evaluation.views_as_creator(version, self) != evaluation.can_view(version, self)
            for version in versions if get(version, 'id'))

    @property
    def collection_or_none(self):
        """The collection version it's in; None for one in none yet, without reading anything"""
        try:
            return self.collection
        except ObjectDoesNotExist:
            return None

    @property
    def evaluator(self):
        """Whose access decides what it finds when an expansion evaluates it: its collection's owner, an org or a user,
        whoever created it. One in no collection yet (being parsed or checked) is evaluated as its creator"""
        collection = self.collection_or_none
        return collection.parent if collection is not None else self.created_by

    @property
    def evaluator_key(self):
        """(owner type, id) of its evaluator, None for none, without loading it"""
        collection = self.collection_or_none
        if collection is not None:
            return (ORG_OBJECT_TYPE, collection.organization_id) if collection.organization_id else (
                USER_OBJECT_TYPE, collection.user_id)
        return (USER_OBJECT_TYPE, self.created_by_id) if self.created_by_id else None

    def set_evaluation(self, evaluation):
        """The evaluation an expansion evaluates it under (None: the default again). What it resolved before is
        forgotten, so it resolves under this one"""
        self._evaluation = evaluation
        self.clear_resolution_cache()

    def default_to(self, evaluation):
        """Evaluated under `evaluation` if it has none yet: the one default a build or a request shares among the
        references it evaluates without one of their own, so OCL's toggle is read once for all of them"""
        if self._evaluation is None:
            self._evaluation = evaluation
        return self

    @property
    def is_plain_code_reference(self):
        """A reference to one concept by its code in a system, with nothing else to apply (no concept version,
        cascade, transform or value set): an expansion evaluates these together (CodeReferenceBatch)"""
        return bool(
            self.system and self.code and not self.resource_version and not self.cascade and not self.transform and
            not self.valueset and not self.is_mapping)

    @property
    def is_resource_versioned(self):
        return bool(self.system and self.code and self.resource_version)

    @staticmethod
    def is_intensional_resource_versions_on():
        return bool(Toggle.get(INTENSIONAL_REFERENCE_RESOURCE_VERSIONS_TOGGLE))

    @staticmethod
    def is_expansion_locked_repo_version_on():
        return bool(Toggle.get(EXPANSION_LOCKED_REPO_VERSION_TOGGLE))

    @staticmethod
    def is_search_options_on():
        return bool(Toggle.get(REFERENCE_SEARCH_OPTIONS_TOGGLE))

    @classmethod
    def atomic_when_locked(cls):
        """A transaction with the locked repo version toggle on; with it off, none, as before"""
        return transaction.atomic() if cls.is_expansion_locked_repo_version_on() else nullcontext()

    @classmethod
    def on_commit_when_locked(cls, callback):
        """After commit with the toggle on, isolated from other callbacks' failures; with it off, at once"""
        if cls.is_expansion_locked_repo_version_on():
            transaction.on_commit(callback, robust=True)
        else:
            callback()

    @staticmethod
    def is_resource_version_repo_resolution_on():
        return bool(Toggle.get(RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE))

    @property
    def names_repo_version(self):
        """As the resolver reads the system: a version field, a version after '|', or a relative URL's fifth segment,
        query dropped (/orgs|users/<owner>/<repo type>/<repo>/<version>/), but HEAD, which no repository URL has"""
        url, url_version = split_canonical(self.system or '')
        path = [] if is_canonical_uri(url) else to_parent_uri(url.split('?')[0]).strip('/').split('/')
        return bool(self.version or url_version) or (len(path) > 4 and path[4] not in ('', HEAD))

    @property
    def can_resolve_to_repo_version_with_resource_version(self):
        return self.is_resource_versioned and not self.names_repo_version

    def should_resolve_to_repo_version_with_resource_version(self):
        return self.can_resolve_to_repo_version_with_resource_version and self.is_resource_version_repo_resolution_on()

    @property
    def unapplied_filters(self):
        """[{property, op}] of the filter entries OCL can't apply, for a reference whose filter applies. Under FHIR's
        rules, one it can't apply in any version it's evaluated in (filter_versions, its own when the build found none,
        else resolve_system_version), each read alone, as _apply_database_filters reads what a version declares"""
        if not self.should_apply_filter() or not self.is_valid_filter():
            return []
        each_version = [None]
        if self.filters_in_database:
            each_version = [[version] for version in self.filter_versions or [
                self.resolve_system_version if self.filter_versions is None else self.own_system_version]]
        return [
            {'property': filter_def.get('property'), 'op': filter_def.get('op')}
            for filter_def in self.filter  # pylint: disable=not-an-iterable
            if any(self.get_filter_clause_property(filter_def, versions) is False for versions in each_version)
        ]

    def to_unresolved_filter(self):
        return {
            'url': self.expression, 'namespace': self.namespace, 'type': UNRESOLVED_FILTER_TYPE,
            'include': self.include, 'reason': REFERENCE_FILTER_NOT_APPLIED, 'filter': self.unapplied_filters
        }

    def to_unresolved_system(self, parameter=None):
        """The entry a build records when it couldn't resolve the reference's code system version; with `parameter`, as
        unresolved by that version parameter's entry, which names no version that exists"""
        entry = {
            'url': self.system, 'namespace': self.resolution_namespace, 'version': self.version,
            'type': 'reference.system'
        }
        return entry if parameter is None else {**entry, 'parameter': parameter}

    def to_unresolved_resource_version(self, repository_not_found=False):
        entry = {
            'url': self.expression,
            'namespace': self.namespace,
            'version': self.resource_version,
            'type': UNRESOLVED_RESOURCE_VERSION_TYPE
        }
        return {**entry, UNRESOLVED_REPOSITORY_NOT_FOUND_MARK: True} if repository_not_found else entry

    @property
    def resource_version_key(self):
        code = self.code if self.is_mapping else decode_string(self.code)
        return self.is_mapping, code, self.resource_version

    def get_repo_versions_with_resource_version(self, repo_version):
        relation = MAPPING_REFERENCE_TYPE if self.is_mapping else CONCEPT_REFERENCE_TYPE
        _, code, resource_version = self.resource_version_key
        code_lookup = 'mnemonic__iexact' if self.ignores_code_case(repo_version) else 'mnemonic'
        return repo_version.active_versions.filter(
            **{f'{relation}__{code_lookup}': code, f'{relation}__version': resource_version}).distinct()

    @staticmethod
    def get_repo_versions_holding_resource_versions(  # pylint: disable=too-many-locals
            references, repo_version, fhir_rules=None):
        """Per resource_version_key, the active versions of repo_version's repository holding it, newest first.
        `fhir_rules`: the rules the expansion evaluates under, if it says (else the first concept reference's)"""
        versions = list(repo_version.active_versions)
        version_ids = [version.id for version in versions]
        keys = {reference.resource_version_key for reference in references}
        # concepts' codes as ignores_code_case says (the references are evaluated under one evaluation)
        if fhir_rules is None:
            concept_reference = next((reference for reference in references if not reference.is_mapping), None)
            fold = bool(concept_reference) and concept_reference.ignores_code_case(repo_version)
        else:
            fold = fhir_rules and database_filters.codes_ignore_case(repo_version)
        holder_ids = {}
        for of_mappings, klass in ((False, Concept), (True, Mapping)):
            ignore_case = fold and not of_mappings
            requested = [key for key in keys if bool(key[0]) == of_mappings]
            if not requested:
                continue
            # folded by the database, as iexact compares: Python's case mapping differs for some letters
            folded = to_database_upper({code for _, code, _ in requested}) if ignore_case else {}
            pairs = {}  # (code as matched, resource version): the keys asking for it
            for key in requested:
                _, code, resource_version = key
                pairs.setdefault((folded.get(code, code), resource_version), []).append(key)
            resource = 'mapping' if of_mappings else 'concept'
            mnemonic = f'{resource}__mnemonic'
            rows = klass.sources.through.objects.filter(
                source_id__in=version_ids,
                **{f'{resource}__version__in': {resource_version for _, resource_version in pairs}})
            codes = {code for code, _ in pairs}
            if ignore_case:
                rows = rows.annotate(matched=Upper(mnemonic)).filter(matched__in=codes).values_list(
                    'matched', f'{resource}__version', 'source_id')
            else:
                rows = rows.filter(**{f'{mnemonic}__in': codes}).values_list(
                    mnemonic, f'{resource}__version', 'source_id')
            for code, resource_version, source_id in rows:
                for key in pairs.get((code, resource_version), []):
                    holder_ids.setdefault(key, set()).add(source_id)
        return {key: [version for version in versions if version.id in ids] for key, ids in holder_ids.items()}

    def find_repo_version_with_resource_version(self, repo_version, locked_versions=None, holding_versions=None):
        """Locked version, else newest release, else HEAD, else newest retired/unreleased version holding it"""
        versions = list(self.get_repo_versions_with_resource_version(repo_version)) if holding_versions is None \
            else holding_versions.get(self.resource_version_key, [])
        return self.pick_repo_version_with_resource_version(versions, locked_versions)

    @staticmethod
    def pick_repo_version_with_resource_version(versions, locked_versions=None):
        """From versions holding a resource version, newest first: locked, else release, else HEAD, else newest"""
        locked_ids = {version.id for version in locked_versions or []}
        return (
            find(versions, lambda version: version.id in locked_ids) or
            find(versions, lambda version: version.released and not version.retired and not version.is_head) or
            find(versions, lambda version: version.is_head) or
            get(versions, '0')
        )

    @cached_property
    def resolved_valuesets(self):
        """Each value set the reference names, with the version it resolves to (one without an id if none)"""
        if not isinstance(self.valueset, list):
            return []
        return [
            (valueset, self.resolve_valueset_version(valueset))
            for valueset in self.valueset if valueset  # pylint: disable=not-an-iterable
        ]

    @cached_property
    def resolve_valueset_versions(self):
        return [version for _, version in self.resolved_valuesets if version.id]

    @cached_property
    def valueset_parameter_misses(self):
        """{value set: the default-valueset-version entry that gave it a version that doesn't exist}"""
        return {}

    @cached_property
    def viewable_valueset_version_ids(self):
        return {
            version.id for version in self.resolve_valueset_versions if self.evaluation.can_view(version, self)}

    @cached_property
    def valueset_expansions(self):
        """{value set version id: its default expansion} for those the reference's viewer can view. Under FHIR's
        rules, what the expansion evaluating it reads for each that doesn't loop (ValueSetImports): for a
        reference with a cascade, as if its evaluation weren't narrowed, since the cascade starts from all it selects"""
        if self._imports is not None:
            with self.evaluation.narrowed_to(None) if self.cascade else nullcontext():
                return {
                    version.id: self._imports.expansion_of(version) for version in self.resolve_valueset_versions
                    if version.id in self.viewable_valueset_version_ids and not self._imports.leads_back(version)
                }
        return {
            version.id: version.expansion for version in self.resolve_valueset_versions
            if version.expansion_uri and version.id in self.viewable_valueset_version_ids
        }

    @cached_property
    def unapplied_valuesets(self):
        """[(value set, reason)] for those the reference names that can't narrow it. One its viewer can't view
        answers as one that doesn't exist"""
        unapplied = []
        for valueset, version in self.resolved_valuesets:
            if not version.id or version.id not in self.viewable_valueset_version_ids:
                unapplied.append((valueset, REFERENCE_VALUESET_NOT_FOUND))
            elif self._imports is not None and self._imports.leads_back(version):
                unapplied.append((valueset, REFERENCE_VALUESET_LOOP))
            elif not self.valueset_expansions.get(version.id):
                unapplied.append((valueset, REFERENCE_VALUESET_NOT_EXPANDED))
        return unapplied

    @staticmethod
    def is_explicit_valueset(valueset, all_forms=True):
        """A version after '|', in either URI form, or in a relative URI's path with or without its trailing slash"""
        url, _, version = valueset.partition('|')
        if is_canonical_uri(valueset):
            return bool(version)
        if not all_forms:
            return valueset != drop_version(valueset)
        return bool(version) or is_versioned_uri(url if url.endswith('/') else url + '/')

    def resolve_valueset_version(self, valueset):
        """A value set named without a version resolves to the version the expansion being built gives its repository
        (default-valueset-version), else to its locked version, if any: those of that expansion when set_valueset_locks
        gave them, else (outside a build) of the collection's default expansion"""
        url, named_version = ExpansionEvaluation.split_version(valueset)
        version, _ = self.evaluation.resolve(Collection, url, self.resolution_namespace, named_version)
        is_explicit = self.is_explicit_valueset(valueset)
        value_set_versions = self._value_set_versions
        if self._valueset_locks is None and self._imports is None and not value_set_versions and self.collection_id:
            value_set_versions = self.collection.value_set_version_rules
        if not is_explicit and value_set_versions:  # by its canonical URL even when that names no version
            alone = version.repository_key if version.id else None  # what the URL names here without a version
            given = value_set_versions.find(alone, VersionRules.canonical_key(url, alone))
            if given:  # the version given, or none when it doesn't exist: never the lock
                if not given.version:
                    self.valueset_parameter_misses[valueset] = given.entry
                return given.version or Collection()
        if version.id and self.collection_id and not is_explicit:
            locked_versions = self.collection.locked_collection_versions if self._valueset_locks is None else \
                self._valueset_locks
            return next((
                locked for locked in locked_versions if drop_version(locked.uri) == drop_version(version.uri)
            ), version)
        return version

    @property
    def value_set_imports(self):
        """How it reads the value sets it imports while an expansion evaluates it under FHIR's rules, else None"""
        return self._imports

    def set_valueset_locks(self, locked_versions, value_set_versions=None, imports=None):
        """Value set versions locked by the expansion this reference is evaluated for (None: those of the
        collection's default expansion), the versions it gives value sets (Rules), and how it reads the value sets it
        imports under FHIR's rules (ValueSetImports; None: their default expansions)"""
        self._valueset_locks = locked_versions
        self._value_set_versions = value_set_versions
        self._imports = imports
        for attr in self.VALUESET_RESOLUTION_CACHE:
            self.__dict__.pop(attr, None)

    VALUESET_RESOLUTION_CACHE = (
        'resolved_valuesets', 'resolve_valueset_versions', 'resolve_valueset_versions_with_unresolved',
        'viewable_valueset_version_ids', 'valueset_expansions', 'unapplied_valuesets', 'valueset_parameter_misses')

    def clear_resolution_cache(self):
        for attr in ('resolution_namespace', 'version_rule', 'own_system_version', 'resolve_expression_system_version',
                     '_declared_filter_properties', *self.VALUESET_RESOLUTION_CACHE):
            self.__dict__.pop(attr, None)

    @cached_property
    def resolve_valueset_versions_with_unresolved(self):
        explicit = []
        evaluated = []
        unapplied = dict(self.unapplied_valuesets)
        unresolved = []
        for valueset, version in self.resolved_valuesets:
            # with the toggle off, classified as before
            to_add = explicit if self.is_explicit_valueset(
                valueset, self.is_expansion_locked_repo_version_on()) else evaluated
            if version.id and not self.evaluation.hides(version):  # one it hides is unapplied, as not found
                to_add.append(version)
            if valueset in unapplied:
                entry = {'url': valueset, 'namespace': self.resolution_namespace, 'type': 'reference.valueset'}
                if unapplied[valueset] in (REFERENCE_VALUESET_NOT_EXPANDED, REFERENCE_VALUESET_LOOP):
                    entry['reason'] = unapplied[valueset]  # it exists: not answered as one not found
                if valueset in self.valueset_parameter_misses:  # as a reference.system entry names its parameter
                    entry['parameter'] = self.valueset_parameter_misses[valueset]
                unresolved.append(entry)
        return explicit, evaluated, unresolved

    def clean(self):
        if not self.is_valid_filter():
            raise ValidationError({'filter': ['Invalid filter schema.']})

        if not self.is_valid_cascade():
            raise ValidationError(
                {'cascade': ['Invalid cascade schema. Either "code" or "filter" must be provided']})

        self.original_expression = str(self.expression)
        if not self.is_static_transform and not self.is_extensional_transform:
            self.transform = None

        self.evaluate()
        is_resolved = bool((self._mappings and self._mappings.exists()) or (self._concepts and self._concepts.exists()))
        if not is_resolved:
            self.last_resolved_at = None
        if not self.reference_type:
            self.reference_type = MAPPING_REFERENCE_TYPE if self.is_mapping else CONCEPT_REFERENCE_TYPE

        if self.expression is None:
            self.expression = self.build_expression()

    EXPRESSION_EQUAL_TOKEN = 'eq'  # an = clause written as property:eq=value (filter_to_querystring)
    # {token: op} of the ops an expression writes as property:token=value
    EXPRESSION_FILTER_TOKENS = {
        **{op: op for op in {*database_filters.PROPERTY_OPS, *database_filters.CODE_OPS} - {OPERATOR_EQUAL}},
        EXPRESSION_EQUAL_TOKEN: OPERATOR_EQUAL}

    def expression_agrees_with_filter(self):
        """Its expression's query string reads (under FHIR's rules) as its structured filter"""
        from core.collections.parsers import CollectionReferenceExpressionStringParser

        def clauses(filter_defs):  # an in of one value is an =; a list's values in any order
            return sorted(
                (filter_def.get('property'), self.OPERATOR_EQUAL if filter_def.get('op') == self.OPERATOR_IN and len(
                    self.get_filter_values(filter_def)) == 1 else filter_def.get('op'),
                 ','.join(sorted(self.get_filter_values(filter_def))) if filter_def.get('op') in (
                     self.OPERATOR_IN, self.OPERATOR_NOT_IN) else filter_def.get('value'))
                for filter_def in filter_defs or [])

        _, separator, querystring = self.expression.partition('?')
        read = CollectionReferenceExpressionStringParser.read_filter_with_ops(querystring) if separator else []
        return clauses(read) == clauses(self.filter)

    @classmethod
    def reads_as_filter_op(cls, prop):
        """A property name the parser would read as property:op (extras.label:regex), so written with its own op"""
        name, _, token = (prop or '').rpartition(':')
        return bool(name) and token in cls.EXPRESSION_FILTER_TOKENS

    # only what splits or changes a value as the parser reads it; spaces stay, so earlier expressions still match
    FILTER_VALUE_ESCAPES = (('%', '%25'), ('&', '%26'), ('=', '%3D'), ('#', '%23'), ('+', '%2B'), ('?', '%3F'))

    @classmethod
    def quote_filter_value(cls, value):
        value = str(value)
        for character, escape in cls.FILTER_VALUE_ESCAPES:
            value = value.replace(character, escape)
        return value

    def filter_to_querystring(self):
        if not self.is_valid_filter():
            return None
        filters = compact(self.filter)
        if filters:
            queries = []
            clauses = Counter(filter_def.get('property') for filter_def in filters)
            for filter_def in filters:  # pylint: disable=not-an-iterable
                operator = filter_def.get('op')
                # under FHIR's rules a property name is escaped as a value is, so one with & or = reads back whole
                prop = self.quote_filter_value(filter_def['property']) if self.evaluation.fhir_rules else \
                    filter_def['property']
                if self.evaluation.fhir_rules and (
                        operator not in self.ALLOWED_FILTER_OPS or clauses[filter_def.get('property')] > 1 or
                        self.reads_as_filter_op(filter_def.get('property'))):
                    # as property:op, one clause each, so p=v and p not-in v are two expressions, and two clauses on
                    # one property aren't one (the parser reads p=v&p=w as one in); = as eq
                    token = self.EXPRESSION_EQUAL_TOKEN if operator == self.OPERATOR_EQUAL else operator
                    queries.append(f'{prop}:{token}={self.quote_filter_value(filter_def.get("value"))}')
                    continue
                if operator == self.OPERATOR_IN:  # repeated, as the parser reads an in back
                    queries += [
                        f'{prop}={self.quote_filter_value(value)}' for value in self.get_filter_values(filter_def)]
                    continue
                value = ','.join(filter_def['value']) if isinstance(filter_def['value'], list) else filter_def['value']
                queries.append(f'{prop}={self.quote_filter_value(value)}')
            return '&'.join(queries)
        return None

    def is_valid_cascade(self):
        if not self.cascade:
            return True
        if self.cascade and not (self.code or self.filter):
            return False
        return True

    def is_valid_filter(self):
        if not self.filter:
            return True

        if not isinstance(self.filter, list):
            return False
        if len(self.filter) != len(compact(self.filter)):
            return False

        return all(map(self.__is_valid_filter_schema, self.filter))

    def get_allowed_filter_properties(self):
        common = ['q', 'exact_match', 'exclude_wildcard', 'exclude_fuzzy', 'search_map_codes', 'include_search_meta']
        if self.is_concept:
            common = [*Concept.es_fields.keys(), *common]
        elif self.is_mapping:
            common = [*Mapping.es_fields.keys(), *common]
        return common

    def get_allowed_filter_properties_but_need_case_switch(self):
        return map(to_camel_case, self.get_allowed_filter_properties())

    @staticmethod
    def __is_valid_filter_schema(filter_def):
        return isinstance(filter_def, dict) and \
               sorted(filter_def.keys()) == sorted(['property', 'op', 'value']) and \
               {type(val) for val in filter_def.values()} == {str}

    def save(self, *args, force_insert=False, force_update=False, using=None,
             update_fields=None):
        super().save(*args, force_insert=force_insert, force_update=force_update, using=using,
                     update_fields=update_fields)

        if self.id and get(self, '_fetched'):
            if self._concepts is not None and self._concepts.exists():
                self.concepts.set(self._concepts)
            if self._mappings is not None and self._mappings.exists():
                self.mappings.set(self._mappings)

    @property
    def is_concept(self):
        return self.reference_type == 'concepts' or is_concept(self.expression)

    @property
    def is_mapping(self):
        return self.reference_type == 'mappings' or is_mapping(self.expression)

    def evaluate(self):
        if self.is_concept:
            self.fetch_concepts()
        elif self.is_mapping:
            self.fetch_mappings()

        self._fetched = True

    def get_related_uris(self):
        # fetching applies the transform, which rewrites the version and expression: put them back on a reference that
        # will be generated later (should_generate_multiple_references), as named. One that won't (an exclusion) is
        # saved as it is rewritten
        named = self.version, self.resource_version, self.expression
        try:
            # read before fetching, whose transform rewrites version
            releases = CascadeReleases(self)
            self.fetch_concepts()
            uris = []
            for resource_type, resources in (('concepts', self._concepts), ('mappings', self._mappings)):
                # by the id the release holds it under, as a generated reference names it
                releases.read_held(resources, resource_type == 'mappings')
                for resource in resources:
                    version = releases.name_for(resource)
                    uri = releases.expression_for(resource, releases.code_for(resource, version, resource_type))
                    if uri != resource.uri:  # that id is the release's alone: name the release too
                        uri = f'/{version}/{resource_type}/'.join(uri.rsplit(f'/{resource_type}/', 1))
                    uris.append(uri)
            return list(dict.fromkeys(uris))
        finally:
            if self.should_generate_multiple_references():
                self.version, self.resource_version, self.expression = named

    @property
    def translation(self):
        return CollectionReferenceTranslator(self).translate()

    def _get_expression_system_version(self, system_version_cache=None):
        if not self.system:
            return None
        if system_version_cache is None:
            return self.resolve_expression_system_version

        cache_key = (self.resolution_namespace, self.system, self.version)
        if cache_key not in system_version_cache:
            system_version_cache[cache_key] = self.resolve_expression_system_version
        return system_version_cache[cache_key]

    def _get_resolved_system_version(self, system_version_cache=None):
        """Resolve and optionally cache the source version for this reference."""
        version = self._get_expression_system_version(system_version_cache)
        if version and self.should_resolve_to_repo_version_with_resource_version():
            return self.find_repo_version_with_resource_version(version) or version
        return version

    def get_default_expansion(self, expansion_cache=None):
        if expansion_cache is None:
            return self.collection.expansion
        if self.collection_id not in expansion_cache:
            expansion_cache[self.collection_id] = self.collection.expansion
        return expansion_cache[self.collection_id]

    def _get_resolved_system_versions(self, system_version_cache=None, expansion_cache=None):
        """The source versions its collection version's expansion recorded for it, else resolved now"""
        expansion = self.get_default_expansion(expansion_cache)
        if expansion and expansion.is_unresolved_resource_version(self):
            return []
        given = expansion.get_source_versions_given(self) if expansion else None
        if given is not None:
            return given
        version = self._get_expression_system_version(system_version_cache)
        if expansion and version:
            recorded = expansion.get_source_versions_resolved_by(self, version)
            if recorded:
                return recorded
        return compact([self._get_resolved_system_version(system_version_cache)])

    def _get_resolved_valueset_versions(self, valueset_version_cache=None, expansion_cache=None):
        """The value set versions its collection version's expansion recorded for it, else resolved now"""
        expansion = self.get_default_expansion(expansion_cache) if self.collection_id else None
        if expansion and (expansion.version_rules or expansion.value_set_version_rules) and expansion.is_default:
            valueset_version_cache = None  # resolved by its version parameters, which the cache isn't kept by
        versions = []
        for valueset in self.valueset if isinstance(self.valueset, list) else []:
            # a named version the expansion recorded stays what it resolved to, even once it's retired
            named = expansion.get_recorded_named_collection_version(valueset) if expansion and valueset else None
            if named:
                versions.append(named)
                continue
            if expansion and expansion.is_valueset_unresolved_by_a_parameter(valueset, self.resolution_namespace):
                continue
            version = self._get_valueset_version(valueset, valueset_version_cache) if valueset else None
            if version:
                recorded = expansion.get_collection_versions_resolved_by(valueset, version) if expansion else []
                versions += recorded or [version]
        return versions

    def _get_valueset_version(self, valueset, valueset_version_cache=None):
        """Resolved now: under the collection's lock without a cache, as before; with one, its latest release"""
        if valueset_version_cache is None:
            version = self.resolve_valueset_version(valueset)
            return version if version.id else None
        cache_key = (self.resolution_namespace, valueset, None)
        if cache_key not in valueset_version_cache:
            url, named_version = ExpansionEvaluation.split_version(valueset)
            version, _ = self.evaluation.resolve(Collection, url, self.resolution_namespace, named_version)
            valueset_version_cache[cache_key] = version if version.id else None
        return valueset_version_cache[cache_key]

    def get_evaluated_repo_version_urls(self, expansion, user, system_version_cache=None):
        """URLs of the repository versions its expansion evaluated it in that `user` can view,
        else of the repositories it names. A version its system names that `user` can't view counts as missing."""
        valueset_versions = self._get_resolved_valueset_versions(expansion_cache={self.collection_id: expansion})
        versions = [*self.get_viewable_system_versions(expansion, user, system_version_cache), *(
            version for version in valueset_versions if version.has_view_access(user))]
        valuesets = self.valueset if isinstance(self.valueset, list) else []
        return [version.uri for version in versions] or compact([self.system, *valuesets])

    def get_viewable_system_versions(self, expansion, user, system_version_cache=None):
        """The versions of its source or collection its expansion evaluated it in that `user` can view. A version its
        system names that `user` can't view counts as missing."""
        named_version = self._get_expression_system_version(system_version_cache) if self.names_repo_version else None
        if named_version and not named_version.has_view_access(user):
            return []
        return [
            version for version in self._get_resolved_system_versions(
                system_version_cache, {self.collection_id: expansion}) if version.has_view_access(user)]

    def is_repository_not_found_for(self, expansion, user, system_version_cache=None):
        """Whether OCL couldn't evaluate it for `user`: no version of its source or collection was found that `user`
        can view, so it answers as one that doesn't exist, not as one that matched nothing"""
        return bool(self.system) and not self.get_viewable_system_versions(expansion, user, system_version_cache)

    @property
    def named_repository(self):
        """Its source or collection as it names it: with the version it states in its version field"""
        return f'version {self.version} of {self.system}' if self.version else self.system

    def get_release_added_after(self, expansion, user, system_version_cache=None, release_head_cache=None):
        """The latest release of its source, when its expansion evaluated it there and its source's HEAD holds
        the concept or mapping it names, both of which `user` can view: added after that release. Else None."""
        if not self.system or not self.code or self.filter or self.valueset or self.names_repo_version:
            return None
        release = self._get_expression_system_version(system_version_cache)
        if not release or release.is_head or not release.released:
            return None
        evaluated = self._get_resolved_system_versions(system_version_cache, {self.collection_id: expansion})
        if any(version.id != release.id for version in evaluated):
            return None
        head = self._get_viewable_release_head(release, user, release_head_cache)
        if not head:
            return None
        # as evaluating it in HEAD would find it
        queryset = head.mappings.filter(mnemonic=self.code) if self.is_mapping else head.concepts.filter(
            mnemonic=decode_string(self.code))
        queryset = queryset.filter(version=self.resource_version) if self.resource_version else queryset.filter(
            id=F('versioned_object_id'))
        return release if queryset.exists() else None

    @staticmethod
    def _get_viewable_release_head(release, user, release_head_cache=None):
        """The release's HEAD, when `user` can view the release and all of HEAD's content. Else None"""
        if release_head_cache is not None and release.id in release_head_cache:
            return release_head_cache[release.id]
        head = release.head if release.has_view_access(user) else None
        head = head if head and head.can_view_all_content(user) else None
        if release_head_cache is not None:
            release_head_cache[release.id] = head
        return head

    def get_evaluated_repo_versions(self, expansion, system_version_cache=None, valueset_version_cache=None):
        """The repository versions its expansion evaluated it in: its system's, else its value sets'"""
        expansion_cache = {self.collection_id: expansion}
        if self.system:
            return self._get_resolved_system_versions(system_version_cache, expansion_cache)
        return self._get_resolved_valueset_versions(valueset_version_cache, expansion_cache)

    def get_resolved_repo_versions_serialized(  # pylint: disable=too-many-arguments
            self, system_version_cache=None, valueset_version_cache=None, expansion_cache=None, user=None):
        """Serialize repository versions resolved from this reference's system and valuesets that `user` can view."""
        expansion_cache = {} if expansion_cache is None else expansion_cache
        system_versions = [
            version for version in self._get_resolved_system_versions(system_version_cache, expansion_cache)
            if version.has_view_access(user)]
        valueset_versions = [
            version for version in self._get_resolved_valueset_versions(valueset_version_cache, expansion_cache)
            if version.has_view_access(user)]
        data = []
        if system_versions:
            from core.sources.serializers import SourceVersionListSerializer
            data += SourceVersionListSerializer(system_versions, many=True, context={'user': user}).data
        if valueset_versions:
            from core.collections.serializers import CollectionVersionListSerializer
            data += CollectionVersionListSerializer(valueset_versions, many=True, context={'user': user}).data
        return data

    @property
    def stated_version(self):
        """The version a reference names for its source (perhaps a wildcard), or None, read as names_repo_version reads
        it: its version field, a version after '|', or a relative URL's fifth segment"""
        if self.version:
            return decode_string(self.version)
        url, version = split_canonical(self.system or '')
        if version:
            return decode_string(version)
        if url and not is_canonical_uri(url):
            path = to_parent_uri(url.split('?')[0]).strip('/').split('/')
            if len(path) > 4 and path[4] not in ('', HEAD):
                return decode_string(path[4])
        return None

    def can_be_evaluated_at(self, version, forced=False):
        """Whether a reference can be evaluated in `version` of its source: it states no version (and
        force-system-version doesn't fix it), or states that version, or a wildcard that names it. Never a reference to
        a concept version"""
        if self.resource_version or forced:
            return False
        stated = self.stated_version
        if not stated:
            return True
        return version_matches(stated, version.version) if is_version_wildcard(stated) else stated == version.version

    def is_scoped(self, versions_match_value):
        """Whether an exclusion keeps to its own version: versionsMatch false, or it names codes or filters in a version
        it states and versionsMatch isn't true"""
        if versions_match_value == 'false':
            return True
        return versions_match_value != 'true' and bool(self.stated_version) and bool(
            self.code or self.filter or self.cascade)


def default_expansion_parameters():
    return {
        "filter": "",
        "date": "",
        "count": 0,
        "offset": 0,
        "includeDesignations": True,
        "activeOnly": False,
        "includeDefinition": False,
        "excludeNested": True,
        "excludeNotForUI": True,
        "excludePostCoordinated": True,
        "exclude-system": "",
        "system-version": "",
        "check-system-version": "",
        "force-system-version": ""
    }


class Expansion(VersionCompareMixin, BaseResourceModel):
    # expansions are rebuilt in place and are too dynamic to be worth persisting a changelog for
    PERSIST_CHANGELOG = False
    COMPARES_BY_SOURCE = True
    COMPARES_HEAD_AS_NEWEST = False  # an expansion's is_head means it's the default, which can be the older one
    SYSTEM_VERSION_UNRESOLVED_TYPE = SYSTEM_VERSION_PARAMETER_TYPE
    REPO_VERSION_RELATIONS = (
        'explicit_source_versions', 'evaluated_source_versions',
        'explicit_collection_versions', 'evaluated_collection_versions'
    )

    class Meta:
        db_table = 'collection_expansions'
        indexes = [
                      models.Index(fields=['uri']),
                      models.Index(name="expansion_mnemonic_like", fields=["mnemonic"], opclasses=["text_pattern_ops"])
                  ] + BaseResourceModel.Meta.indexes

    parameters = models.JSONField(default=dict, null=True, blank=True)
    canonical_url = models.URLField(null=True, blank=True)
    text = models.TextField(null=True, blank=True)
    concepts = models.ManyToManyField('concepts.Concept', blank=True, related_name='expansion_set')
    mappings = models.ManyToManyField('mappings.Mapping', blank=True, related_name='expansion_set')
    collection_version = models.ForeignKey(
        'collections.Collection', related_name='expansions', on_delete=models.CASCADE)
    is_processing = models.BooleanField(default=False)
    explicit_collection_versions = models.ManyToManyField(
        'collections.Collection', related_name='expansions_explicit_collection_versions_set')
    evaluated_collection_versions = models.ManyToManyField(
        'collections.Collection', related_name='expansions_evaluated_collection_versions_set')
    explicit_source_versions = models.ManyToManyField(
        'sources.Source', related_name='expansions_explicit_source_versions_set')

    def delete(self, *args, **kwargs):  # pylint: disable=arguments-differ
        """
        Its concepts and mappings keep its name and URLs in their search documents until they're indexed again, as a
        deleted collection version's do (Collection.delete). Once the delete commits, they are. A version's delete
        cascades to its expansions without this, as Collection.delete reindexes theirs.
        Its row is locked before its members are read. A member that joins commits its foreign key check under a lock
        on that row, so it either joined before the read or, once the delete commits, fails to join.
        """
        with transaction.atomic():
            list(Expansion.objects.select_for_update().filter(id=self.id).values_list('id', flat=True))
            reindex_members = self.get_members_reindex()
            try:
                return super().delete(*args, **kwargs)
            finally:  # a rollback drops this
                transaction.on_commit(reindex_members, robust=True)

    def soft_delete(self):
        """Its members' search documents drop it once this commits (the documents leave out inactive expansions)."""
        if self.is_active:
            with transaction.atomic():
                super().soft_delete()
                transaction.on_commit(self.get_members_reindex(), robust=True)

    def undelete(self):
        if not self.is_active:
            with transaction.atomic():
                super().undelete()
                transaction.on_commit(self.get_members_reindex(), robust=True)

    def get_members_reindex(self):
        """A callable that indexes again the concepts and mappings it has now, whose documents name it."""
        concept_ids = set(
            Expansion.concepts.through.objects.filter(expansion_id=self.id).values_list('concept_id', flat=True))
        mapping_ids = set(
            Expansion.mappings.through.objects.filter(expansion_id=self.id).values_list('mapping_id', flat=True))
        collection_version = self.collection_version
        user = get(collection_version, 'head.updated_by') or collection_version.updated_by
        return lambda: collection_version.queue_children_reindex(concept_ids, mapping_ids, user)
    evaluated_source_versions = models.ManyToManyField(
        'sources.Source', related_name='expansions_evaluated_source_versions_set')
    unresolved_repo_versions = ArrayField(models.JSONField(), default=list, null=True, blank=True)
    # the code system supplements applied when it was built under FHIR's rules, one entry a supplement version and a
    # source version it applied to (core.sources.supplements.SupplementUse.entry); empty otherwise
    supplements_used = ArrayField(models.JSONField(), default=list, null=True, blank=True)
    # the codes in reserved code spaces it holds that no concept defines, when built under FHIR's rules: one entry a
    # code, or one for all of a source version's (core.collections.reserved_members); empty otherwise
    reserved_codes = ArrayField(models.JSONField(), default=list, null=True, blank=True)
    # how it builds outside its parameters, so a rebuild repeats it: lock, made by the old lock seed; latest, any
    # version's made under the lock toggle (set_built_as_release), under locks, HEAD rows swapped, cascades uncapped
    built_with = models.CharField(
        max_length=10, null=True, blank=True,
        choices=[(choice, choice) for choice in (VERSION_EXPANSION_LOCK, VERSION_EXPANSION_LATEST)])
    # the summary core.collections.health computes (null: never computed), and whether it matches the members now
    health = models.JSONField(null=True, blank=True)
    health_is_current = models.BooleanField(null=True, blank=True)
    # bumped by every mark, so a computation that started before a change can't store its result as current
    health_revision = models.IntegerField(default=0)
    # when the nightly recheck last queued it, so the ones tried longest ago go first
    health_checked_at = models.DateTimeField(null=True, blank=True)
    HEALTH_FIELDS = ('health', 'health_is_current', 'health_revision', 'health_checked_at')
    # the locked repo versions deleted since it was built, recorded at delete time: the delete drops the lock itself
    deleted_locked_repo_versions = ArrayField(models.JSONField(), default=list, null=True, blank=True)
    # when its last build failed, which may have left its members partial; a build that succeeds clears it
    build_failed_at = models.DateTimeField(null=True, blank=True)
    # which rules it was built under (MemberVersions). Null: not FHIR's. False: FHIR's, with one
    # version of each source. True: FHIR's, with its concept members recorded by source version (ConceptMembership)
    versions_apart = models.BooleanField(null=True, blank=True)
    # whether its members came from builds under FHIR's rules (True) or OCL's own (False), as its last whole build
    # recorded (MemberVersions.finish). Null: not known (an add under other rules, or older): versions_apart says
    built_under_fhir_rules = models.BooleanField(null=True, blank=True)
    # {reference id: the value set versions its build under FHIR's rules evaluated again for it, rather than read their
    # default expansions as they were (ValueSetImports.expansion_of)}. Null: not recorded (built before it was)
    evaluated_again = models.JSONField(null=True, blank=True)
    # when the build it's processing for was known to be queued (record_build_queued); cleared as a build starts or ends
    build_queued_at = models.DateTimeField(null=True, blank=True)
    # True: the system made it for its version. False: a request did. Null: made before this was recorded
    is_automatic = models.BooleanField(null=True, blank=True)
    SEPARATELY_WRITTEN_FIELDS = (
        *HEALTH_FIELDS, 'deleted_locked_repo_versions', 'build_failed_at', 'versions_apart', 'build_queued_at',
        'built_under_fhir_rules', 'evaluated_again')

    @property
    def is_head(self):
        return self.is_default

    @property
    def has_unlisted_members(self):
        """Whether it holds codes it can't list: all of a source version's reserved code spaces (reserved_codes)"""
        return any(entry.get('all') for entry in self.reserved_codes or [])  # pylint: disable=not-an-iterable

    @property
    def is_auto_generated(self):
        """Made for its version by the system, whatever it's named (is_automatic). One made before that was recorded:
        named as its version's automatic expansion, with parameters one has"""
        if self.is_automatic is not None:
            return self.is_automatic
        return self.mnemonic == self.auto_generated_mnemonic and self.has_automatic_parameters

    @property
    def has_automatic_parameters(self):
        """The default parameters, or those version create's seed set from HEAD's (built_with), as an automatic
        expansion has"""
        parameters = ExpansionParameters.normalize_keys(self.parameters or {})
        return bool(self.built_with) or not parameters or parameters == default_expansion_parameters()

    @property
    def auto_generated_mnemonic(self):
        version = self.collection_version_name or get(self, 'collection_version.version')
        if version:  # version derived from the uri is url-encoded
            version = decode_string(version, plus=False)
        return self.get_auto_expand_mnemonic(version)

    @staticmethod
    def get_auto_expand_mnemonic(version):
        # a repo version may contain characters that are not valid in a mnemonic (e.g. 'v1 rc1'),
        # replace them with a hyphen so that the auto generated mnemonic stays valid
        mnemonic = NAMESPACE_INVALID_CHAR_REGEX.sub('-', f"autoexpand-{version}")
        return CONSECUTIVE_HYPHENS_REGEX.sub('-', mnemonic)

    @staticmethod
    def get_resource_url_kwarg():
        return Expansion.get_url_kwarg()

    @staticmethod
    def get_url_kwarg():
        return 'expansion'

    @property
    def parent(self):
        return self.collection_version

    @property
    def is_default(self):
        return self.uri == self.collection_version.expansion_uri

    def update_collection_counts(self):
        # read again: this may have become the default expansion since it was loaded
        version = Collection.objects.filter(id=self.collection_version_id, expansion_uri=self.uri).first()
        if version:
            version.update_children_counts()

    def delete_version_export(self):
        """
        After this expansion is re-evaluated, the export file of its released version made from it may list other
        members, and it's served whatever its date whenever this is the default, so it's deleted and the next request
        builds a new one. HEAD's file is keyed on its last change, which the re-evaluation's removals move.
        """
        version = Collection.objects.filter(id=self.collection_version_id).first()
        if version and not version.is_head:
            version.expansion_uri = self.uri  # never saved: the paths of the files made from this expansion
            try:
                version.delete_export_keys()
            except Exception:  # pylint: disable=broad-except
                # the re-evaluation still ends, so the expansion stops processing
                logger.exception('Deleting the export of %s after its re-evaluation failed', version.uri)

    @property
    def expansion(self):
        return self.mnemonic

    def get_concepts_queryset(self):
        return self.concepts.filter()

    def get_mappings_queryset(self):
        return self.mappings.filter()

    @classmethod
    def compare(cls, version1, version2, verbosity=0):
        return cls.with_concept_versions(super().compare(version1, version2, verbosity), version1, version2)

    @classmethod
    def changelog(cls, version1, version2, verbosity=0):
        return cls.with_concept_versions(super().changelog(version1, version2, verbosity), version1, version2)

    @classmethod
    def get_checksum_map(cls, version, resource):
        """As VersionCompareMixin's, one entry a concept, by source and code. An expansion that keeps two versions of a
        source apart (MemberVersions) can hold two versions of a concept: the newest is compared, and
        its versions are compared apart (with_concept_versions)"""
        if resource != 'concepts' or not version.versions_apart:
            return super().get_checksum_map(version, resource)
        return ChecksumDiff.build_map(version.concepts.order_by('versioned_object_id', '-id').distinct(
            'versioned_object_id').only('mnemonic', 'checksums', 'retired', 'parent'), by_source=cls.COMPARES_BY_SOURCE)

    def get_concept_versions(self):
        """{(the URL of a concept, the id of a source version it's a member in, or None when that isn't known)}: its
        memberships, or, built without FHIR's rules, the versions it recorded that contain each member"""
        members = dict(self.concepts.values_list('id', 'versioned_object__uri'))
        pairs = set(ConceptMembership.objects.filter(
            expansion_id=self.id, concept_id__in=list(members)).values_list('concept_id', 'source_version_id')) \
            if self.versions_apart else self.get_legacy_memberships()
        held = {concept_id for concept_id, _ in pairs}
        return {(members[concept_id], version_id) for concept_id, version_id in pairs} | {
            (uri, None) for concept_id, uri in members.items() if concept_id not in held}

    @staticmethod
    def with_concept_versions(result, version1, version2):
        """
        A comparison of two expansions, one of which keeps versions apart, also lists in concept_versions the
        (concept, version) memberships each has that the other hasn't: each as its concept's URL and the version, which
        is named only when it's a public release
        """
        if not (version1.versions_apart or version2.versions_apart):
            return result
        from core.sources.models import Source
        before, after = version1.get_concept_versions(), version2.get_concept_versions()
        labels = dict(Source.objects.filter(
            Source.get_viewable_versions_criteria(None),
            id__in={version_id for _, version_id in before | after if version_id}).values_list('id', 'version'))

        def entries(pairs):
            named = {(uri, labels.get(version_id)) for uri, version_id in pairs}
            return [{'concept': uri, 'version': version}
                    for uri, version in sorted(named, key=lambda entry: (entry[0], entry[1] or ''))]
        result['concept_versions'] = {'removed': entries(before - after), 'added': entries(after - before)}
        return result

    def get_member_counts(self):
        """Its summary: how many of its concepts and of its mappings are active (not retired), and retired."""
        counts = {}
        for resource in ('concepts', 'mappings'):
            for key, count in getattr(self, resource).aggregate(
                    active=models.Count('id', filter=models.Q(retired=False, is_active=True)),
                    retired=models.Count('id', filter=models.Q(retired=True))).items():
                counts[f'{key}_{resource}'] = count
        return counts

    @property
    def owner_url(self):
        return to_owner_uri(self.uri)

    @property
    def collection_version_url(self):
        url = get(self.collection_kwargs, 'url')
        if url and url.endswith('/HEAD/'):
            url = '/'.join(url.rsplit('/HEAD/', 1))
        return url

    @property
    def collection_version_name(self):
        return get(self.collection_kwargs, 'version')

    @property
    def collection_version_mnemonic(self):
        return get(self.collection_kwargs, 'repo')

    @cached_property
    def collection_kwargs(self):
        return to_parent_kwargs_from_uri(self.uri)

    def batch_index(self, queryset, document, **kwargs):  # pylint: disable=arguments-differ
        """
        Override: appends this expansion's collection membership fields, derived from its uri and mnemonic, to each
        resource's ES doc, with a Painless script that keeps other expansions' values. Docs not yet in ES are indexed
        whole. Whether it's still active is checked with an exists() query on its row (id, is_active=True): before each
        batch's actions are generated, so a batch writes nothing once it's inactive, and again after a batch that
        generated any has been sent. Inactive by then, the write may have landed after its delete's member reindex, so
        the batch's members are queued for another, as the super admin's. Otherwise the delete's own comes after.
        """
        if get(settings, 'TEST_MODE', False):
            return None

        collection_fields = self._get_resources_index_collection_fields()
        from core.common.models import BaseModel  # avoid circular import at module level
        index_name = document()._index._name  # pylint: disable=protected-access

        written = set()  # the batches that generated actions, whether or not their bulk call then failed

        def is_active():
            return Expansion.objects.filter(id=self.id, is_active=True).exists()

        def get_actions(batch_ids):
            if not is_active():  # deleted since: its tags are gone
                return
            written.add(tuple(batch_ids))
            for rid in batch_ids:
                yield {
                    '_op_type': 'update',
                    '_index': index_name,
                    '_id': rid,
                    'retry_on_conflict': 3,
                    'script': {
                        'source': ESScript.APPEND_COLLECTION_FIELDS_SCRIPT,
                        'params': collection_fields,
                    },
                }

        def reindex_if_deleted(batch_ids):  # its collection may be gone too, with its owner
            if tuple(batch_ids) in written and not is_active():
                ids = (set(), set(batch_ids)) if queryset.model is Mapping else (set(batch_ids), set())
                from core.users.models import UserProfile
                transaction.on_commit(
                    lambda: Collection.queue_resources_reindex(*ids, UserProfile.get_super_admin()), robust=True)

        return BaseModel.batch_index_partial_by_ids(
            queryset, document, get_actions,
            on_bulk_error=lambda err: BaseModel.full_index_missing_docs_or_raise(
                err, queryset, document, kwargs.get('prefetch', []), kwargs.get('select_related', [])
            ),
            after_batch=reindex_if_deleted
        )

    def apply_parameters(self, queryset, is_concept_queryset):
        """Its parameters, and its collection version's own rule on retired concepts (Collection.include_retired)"""
        return ExpansionParameters.of_version(self.parameters, is_concept_queryset, self.collection_version).apply(
            queryset)

    def index_concepts(self, concept_ids=None):
        should_run = len(concept_ids) > 0 if concept_ids is not None else self.concepts.exists()
        if should_run:
            if get(settings, 'TEST_MODE', False):
                index_expansion_concepts(self.id, self.concepts.count(), concept_ids)
            else:
                Task.queue_on_commit(
                    index_expansion_concepts, (self.id, self.concepts.count(), concept_ids), queue='indexing',
                    user=get_current_authorized_user() or self.updated_by, persist_args=True)

    def index_mappings(self, mapping_ids=None):
        should_run = len(mapping_ids) > 0 if mapping_ids is not None else self.mappings.exists()
        if should_run:
            if get(settings, 'TEST_MODE', False):
                index_expansion_mappings(self.id, self.mappings.count(), mapping_ids)
            else:
                Task.queue_on_commit(
                    index_expansion_mappings, (self.id, self.mappings.count(), mapping_ids), queue='indexing',
                    user=get_current_authorized_user() or self.updated_by, persist_args=True)

    @staticmethod
    def to_ref_list(references):
        if isinstance(references, CollectionReference):
            return [references]
        if isinstance(references, list):
            return references
        return references.all()

    @classmethod
    def to_ref_list_separated(cls, references):
        refs = cls.to_ref_list(references)
        if isinstance(refs, QuerySet):
            return refs.filter(include=True), refs.exclude(include=True)
        return split_list_by_condition(refs, lambda ref: ref.include)

    def delete_references(self, references, readd=True):
        """readd=False: what the references kept also select isn't added again, as a rebuild follows (queue_rebuild)"""
        refs, _ = self.to_ref_list_separated(references)
        concept_ids = []
        mapping_ids = []
        for reference in refs:
            concept_ids.extend(list(reference.concepts.values_list('id', flat=True)))
            mapping_ids.extend(list(reference.mappings.values_list('id', flat=True)))

        def process(queryset, rel, ids):
            if ids:
                ids = compact(set(ids))
                filters = {'id__in': ids}
                queryset.set(queryset.exclude(**filters))
                CollectionReference.on_commit_when_locked(
                    lambda: batch_index_resources.apply_async((rel, filters), queue='indexing', permanent=False))

        is_test_mode = get(settings, 'TEST_MODE', False)
        removed_reference_ids = [ref.id for ref in self.to_ref_list(references)]
        readd_args = (self.id, removed_reference_ids)
        readd_task = readd_references_to_expansion_on_references_removal
        is_readding = readd and bool(concept_ids or mapping_ids)
        if self.versions_apart is not None:
            # built under FHIR's rules: these go in every version, and only these are added again (readd_selected)
            selected = self.with_other_versions(concept_ids, mapping_ids)
            if may_hold(self, refs):
                selected['reserved'] = True
                is_readding = readd
            readd_args = (*readd_args, selected)
        readd_record = None
        if is_readding and not is_test_mode and \
                CollectionReference.is_expansion_locked_repo_version_on():
            # recorded before members go, so new versions don't copy this expansion until the re-add succeeds
            readd_record = Task.new(
                queue='default', user=self.collection_version.updated_by, name=readd_task.name, args=list(readd_args))

        process(self.concepts, 'concept', concept_ids)
        process(self.mappings, 'mapping', mapping_ids)
        if self.versions_apart and concept_ids and ExpansionEvaluation().fhir_rules:
            # their memberships go with them, and the re-add records them again. Without the rules the re-add rebuilds
            # it as OCL builds, and nothing touches its memberships
            ConceptMembership.objects.filter(expansion_id=self.id, concept_id__in=set(concept_ids)).delete()

        if is_readding:
            if is_test_mode:
                readd_task(*readd_args)
            elif readd_record:
                # after commit, so the re-add never runs while the removed references are still there
                transaction.on_commit(lambda: readd_task.apply_async(
                    readd_args, queue='default', task_id=readd_record.id, persist_args=True))
            else:
                readd_task.apply_async(readd_args, queue='default', permanent=False)

    def with_other_versions(self, concept_ids, mapping_ids):
        """{'concepts': versioned object ids, 'mappings': the same} of these, with their other versions that are members
        added to them"""
        selected = {}
        for rel, klass, ids in (('concepts', Concept, concept_ids), ('mappings', Mapping, mapping_ids)):
            selected[rel] = list(
                klass.objects.filter(id__in=ids).values_list('versioned_object_id', flat=True).distinct())
            ids.extend(getattr(self, rel).filter(versioned_object_id__in=selected[rel]).values_list('id', flat=True))
        return selected

    def readd_selected(self, selected, removed_ids):
        """After references were removed from an expansion built under FHIR's rules: what they selected
        (with_other_versions) is added again, as the includes that selected it too select it now. `reserved`, when they
        can have held reserved codes: those are worked out again from all the references left"""
        references = self.collection_version.references.exclude(id__in=removed_ids)
        includes, only = references.filter(include=True), {rel: selected[rel] for rel in ('concepts', 'mappings')}
        if any(only.values()):
            self.add_references([*includes.filter(id__in=ReferencedConcept.objects.filter(
                reference__in=includes, concept__versioned_object_id__in=selected['concepts']).values('reference_id')
            ).union(includes.filter(id__in=ReferencedMapping.objects.filter(
                reference__in=includes, mapping__versioned_object_id__in=selected['mappings']).values('reference_id'))
            ).order_by('id'), *references.exclude(include=True).order_by('id')], is_adding_all=True, only=only)
        if not selected.get('reserved'):
            return
        if not ExpansionEvaluation().fhir_rules:
            self.forget_reserved_codes()
            return
        for _ in range(READD_RESERVED_ATTEMPTS):
            given = list(references.order_by('id'))  # in the order they were added, as a build reads them
            self.add_references(list(filter(can_hold, given)), is_adding_all=True, only={
                'concepts': [], 'mappings': [], 'reserved': True})
            # another edit can have added or removed some meanwhile, and its own task finished first
            if {reference.id for reference in given} == set(references.values_list('id', flat=True)):
                return
        logger.warning('Expansion %s: its references kept changing while its reserved codes were worked out again, '
                       'so they may be out of date until it is re-evaluated', self.id)
        self.mark_health_out_of_date()

    def forget_reserved_codes(self):
        """
        A removal's re-add under OCL's own rules (the FHIR rules switched off) of an expansion built under FHIR's: its
        reserved codes can't be worked out again, so it's no longer one built under them, as an edit under OCL's rules
        leaves it (MemberVersions.decide). It holds none until it's rebuilt (ReservedMembers.reserves), and its health
        is out of date
        """
        fields = {'reserved_codes': [], 'versions_apart': None, 'built_under_fhir_rules': None}
        if all(getattr(self, name) in (value, None) for name, value in fields.items()):
            return
        for name, value in fields.items():
            setattr(self, name, value)
        Expansion.objects.filter(id=self.id).update(**fields)
        self.mark_health_out_of_date()

    @staticmethod
    def save_selected(reference, concepts, mappings, only):
        """What a reference selected, saved for it; of `only` some concepts and mappings, those alone"""
        if only is None:
            reference.concepts.set(concepts)
            reference.mappings.set(mappings)
            return
        with transaction.atomic():  # a re-add that runs again finds its includes by what's saved for them
            for saved, selected, roots in (
                    (reference.concepts, concepts, only['concepts']), (reference.mappings, mappings, only['mappings'])):
                saved.remove(*saved.model.ids_of(saved, roots))
                saved.add(*selected)

    def delete_expressions(self, expressions):  # Deprecated: Old way, must use delete_references instead
        concepts_filters = None
        mappings_filters = None
        if expressions == ALL:
            concept_ids = list(self.concepts.values_list('id', flat=True))
            mapping_ids = list(self.mappings.values_list('id', flat=True))
            if self.reserved_codes:
                self.reserved_codes = []
                self.save(update_fields=['reserved_codes', 'updated_at'])
            if concept_ids:
                concepts_filters = {'id__in': concept_ids}
                self.concepts.clear()
                if self.versions_apart:
                    self.forget_memberships(lambda: ConceptMembership.objects.filter(expansion_id=self.id).delete())
            if mapping_ids:
                mappings_filters = {'id__in': mapping_ids}
                self.mappings.clear()
        else:
            concept_expressions = [expression for expression in expressions if is_concept(expression)]
            mapping_expressions = [expression for expression in expressions if is_mapping(expression)]
            if concept_expressions:
                concepts_filters = {'uri__in': concept_expressions}
                self.concepts.set(self.concepts.exclude(**concepts_filters))
                if self.versions_apart:
                    self.forget_memberships(lambda: ConceptMembership.objects.filter(
                        expansion_id=self.id, concept__uri__in=concept_expressions).delete())
            if mapping_expressions:
                mappings_filters = {'uri__in': mapping_expressions}
                self.mappings.set(self.mappings.exclude(**mappings_filters))

        if not get(settings, 'TEST_MODE', False):
            # with the toggle on, after commit, so indexing doesn't read members not yet removed
            if concepts_filters:
                CollectionReference.on_commit_when_locked(lambda: batch_index_resources.apply_async(
                    ('concept', concepts_filters), queue='indexing', permanent=False))
            if mappings_filters:
                CollectionReference.on_commit_when_locked(lambda: batch_index_resources.apply_async(
                    ('mapping', mappings_filters), queue='indexing', permanent=False))

    def forget_memberships(self, delete):
        """Members taken out of an expansion that keeps versions apart: their memberships deleted (`delete`) under
        FHIR's rules; without them nothing touches its memberships, and it no longer keeps versions apart, so the next
        build under the rules clears them"""
        if ExpansionEvaluation().fhir_rules:
            delete()
        else:
            self.versions_apart = None
            Expansion.objects.filter(id=self.id).update(versions_apart=None)

    @staticmethod
    def get_system_version_namespace(owner_url):
        # without the URL registries a namespace would limit canonical URLs to the owner's repositories
        return owner_url if Toggle.get(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE) else None

    @staticmethod
    def resolve_system_version_entries(value, namespace=None, evaluation=None):
        """Each system-version entry with the repo version it resolves to (one without an id when unresolved), under
        the evaluation, if given"""
        from core.sources.models import Source
        evaluation = evaluation or ExpansionEvaluation()
        entries = []
        for entry in compact([entry.strip() for entry in (value or '').split(',')]):
            url, version = ExpansionEvaluation.split_version(entry)
            entries.append((entry, evaluation.resolve(Source, url, namespace, version)[0]))
        return entries

    def get_recorded_system_version(self, entry, version):
        """The version of the entry's source this expansion recorded, if the entry names none; else the one it
        resolves to now"""
        url, named_version = ExpansionEvaluation.split_version(entry)
        path = to_parent_uri(url.split('?')[0])  # as the resolver reads it
        if not named_version and (is_canonical_uri(url) or f"{path.rstrip('/')}/" == version.versioned_object_url):
            for relation in ('evaluated_source_versions', 'explicit_source_versions'):
                recorded = getattr(self, relation).filter(
                    uri__startswith=version.versioned_object_url, is_active=True).order_by('-id').first()
                if recorded:
                    return recorded
        return version

    @classmethod
    def get_system_version_entry_repos(cls, value, namespace=None):
        """Each system-version entry with the repository it names and the version it asks for.
        An entry that doesn't resolve still names a repository, by its URL without the version; one it can't read
        (is_unreadable_canonical) names none."""
        from core.sources.models import Source
        repos = []
        for entry, version in cls.resolve_system_version_entries(value, namespace):
            if is_unreadable_canonical(entry):
                continue
            url, requested = split_canonical(entry)
            if version.id:
                repo_url, requested = drop_version(version.uri), version.version
            elif is_canonical_uri(url):
                repo, _ = Source.resolve_reference_expression(url, namespace)
                repo_url = drop_version(repo.uri) if repo.id else url
            else:
                path = url if url.endswith('/') else url + '/'
                repo_url = drop_version(path)
                requested = requested or path[len(repo_url):].strip('/') or None
            repos.append((entry, repo_url, requested))
        return repos

    @staticmethod
    def get_unreadable_system_version_entries(value):
        """The system-version entries it can't read (is_unreadable_canonical)"""
        return [entry for entry in ExpansionParameters.entries_of(value) if is_unreadable_canonical(entry)]

    @classmethod
    def get_system_version_conflicts(cls, value, namespace=None):
        """The system-version entries naming different versions of one repository, by the repository's URL."""
        entries_by_repo = {}
        for entry, repo_url, requested in cls.get_system_version_entry_repos(value, namespace):
            entries_by_repo.setdefault(repo_url, {}).setdefault(requested, entry)
        return {
            repo_url: list(entries.values()) for repo_url, entries in entries_by_repo.items() if len(entries) > 1
        }

    def add_references(  # pylint: disable=too-many-locals,too-many-statements,too-many-branches,too-many-arguments
            self, references, index=True, is_adding_all=False, attempt_reevaluate=True, force_reevaluate=False,
            evaluation=None, keep_locks=False, only=None, is_new=False):
        """`evaluation`, an ExpansionEvaluation, is what its references and parameters resolve under while it
        evaluates them. Without one, each resolves under its own default, as before. One open at request time
        indexes nothing and writes nothing back to the references or to health. `keep_locks`: rebuilt from scratch,
        it keeps the versions it evaluated, as an add would; keeping versions apart, those its references still use.
        `only`: the concepts and mappings its includes bring in, after a removal (MemberVersions). `is_new`: it's a new
        release's, given all its references"""
        is_request_time = bool(evaluation and evaluation.is_request_time)
        if is_request_time:
            evaluation.check_own(self)
        index = index and not is_request_time
        include_refs, exclude_refs = self.to_ref_list_separated(references)
        explicit_valueset_versions = []
        explicit_system_versions = []
        evaluated_valueset_versions = []
        evaluated_system_versions = []
        pinned_system_versions = []  # those that concept and mapping versions were found in
        unresolved_repo_versions = []
        # what this add evaluated: earlier entries for these are replaced by what it finds now
        evaluated_entry_keys = set()
        _system_version_cache = {}
        given_ids = []

        if not is_adding_all:
            exclude_ids = [ref.id for ref in exclude_refs]
            given_ids = [*(ref.id for ref in include_refs), *exclude_ids]
            existing_exclude_refs = self.collection_version.references.exclude(
                include=True).exclude(id__in=exclude_ids).order_by('id')
            if isinstance(exclude_refs, QuerySet):
                exclude_refs |= existing_exclude_refs
            else:
                exclude_refs += [*existing_exclude_refs.all()]

        index_concepts = index_mappings = []
        previous_concept_ids = previous_mapping_ids = set()

        # built with lock, the versions its wildcard references picked (HEAD's, copied when it was created), kept
        # through a rebuild as value set locks are, so under FHIR's rules a rebuild gives the same members
        wildcard_picks = list(self.explicit_source_versions.filter(is_active=True)) if (
            self.built_with == VERSION_EXPANSION_LOCK and any(
                ref.names_wildcard_version for ref in [*include_refs, *exclude_refs])) else []
        kept_valueset_locks = None
        falls_back = self.system_versions_that_fall_back  # read before a rebuild clears what it's read from
        # nor, in the value sets it imports, one that left a reference there unresolved when it was last built
        falls_back_in_imports = falls_back - {
            entry.get('parameter') for entry in self.unresolved_repo_versions or []
            if entry.get('via') and entry.get('type') == 'reference.system'}
        if force_reevaluate and is_adding_all:
            if self.built_with == VERSION_EXPANSION_LOCK:
                # value set locks have no parameter, so a lock-built expansion keeps those it was created with
                kept_valueset_locks = list(self.evaluated_collection_versions.filter(is_active=True).order_by('-id'))
            # from scratch: drop members and version locks, keep the expansion id
            previous_concept_ids = set(self.concepts.values_list('id', flat=True))
            previous_mapping_ids = set(self.mappings.values_list('id', flat=True))
            self.concepts.clear()
            self.mappings.clear()
            self.explicit_collection_versions.clear()
            self.explicit_source_versions.clear()
            if not keep_locks:
                if kept_valueset_locks is None:
                    self.evaluated_collection_versions.clear()
                self.evaluated_source_versions.clear()
            self.unresolved_repo_versions = []

        # attempt_reevaluate is False for delete reference(s)
        should_reevaluate = force_reevaluate or (attempt_reevaluate and not self.is_auto_generated)

        resolve_by_resource_version = CollectionReference.is_resource_version_repo_resolution_on()
        # one built with lock or latest keeps evaluating as it was built, whatever the toggle is now
        use_any_lock = CollectionReference.is_expansion_locked_repo_version_on() or bool(self.built_with)
        lock_filters = {} if use_any_lock else {'released': True, 'retired': False}
        should_write_back = use_any_lock and self.is_default and not is_request_time
        valueset_locks = None
        valueset_locked_refs = []
        evaluated_refs = []
        member_refs = []  # those a build that keeps versions apart evaluated
        if use_any_lock:
            # this expansion's own value set locks, not the default expansion's
            valueset_locks = list(self.evaluated_collection_versions.filter(is_active=True).order_by('-id')) \
                if kept_valueset_locks is None else kept_valueset_locks
        resolved_ref_ids = []
        unresolved_ref_ids = []
        locked_system_versions = []
        if resolve_by_resource_version:
            locked_system_versions = list(self.evaluated_source_versions.all())
            # resource-versioned references last, so they can reuse the lock the others set
            include_refs = sorted(
                include_refs, key=lambda ref: ref.can_resolve_to_repo_version_with_resource_version)
        pinned_refs = [
            ref for ref in [*include_refs, *exclude_refs] if ref.can_resolve_to_repo_version_with_resource_version
        ] if resolve_by_resource_version else []
        _holding_versions_cache = {}

        # the namespace its own references and system-version resolve in, read once: a toggle read per reference
        owner_namespace = self.get_system_version_namespace(self.collection_version.parent_url)
        include_system_versions = []
        unresolved_system_versions = []
        system_versions_held_apart = False
        # one evaluation for the build's own questions, so OCL's toggle is read once at most
        build_evaluation = evaluation or ExpansionEvaluation()
        if attempt_reevaluate and not should_reevaluate and (get(only, 'reserved') or VersionRules.of(
                self, build_evaluation, system_version_differs=True)):
            # an auto-generated one too, where a version parameter decides what's recorded, or for reserved codes, which
            # have no saved results
            should_reevaluate = True
        # under FHIR's rules, the source version that selected each concept member (MemberVersions)
        kept = MemberVersions(
            self, build_evaluation, [*include_refs, *exclude_refs], from_scratch=force_reevaluate and is_adding_all,
            is_edit=bool(only) or not (is_adding_all and attempt_reevaluate or is_new),
            is_add=not (is_adding_all or force_reevaluate), given_ids=given_ids, only=only)
        if kept.on and not should_reevaluate:
            # saved results don't say which version selected what (and one with value sets held them by concept
            # version): evaluated again, with the expansion's parameters
            should_reevaluate = True
        kept.reevaluating = should_reevaluate
        # under FHIR's rules, the codes in reserved code spaces it holds that no concept defines
        reserved = ReservedMembers(
            self, build_evaluation, kept,
            from_scratch=force_reevaluate and is_adding_all or bool(get(only, 'reserved')))
        system_versions = ExpansionParameters.get_system_version(self.parameters)
        if should_reevaluate and system_versions:
            namespace = owner_namespace
            evaluated_entry_keys.add((self.SYSTEM_VERSION_UNRESOLVED_TYPE,))
            for _system, version in self.resolve_system_version_entries(system_versions, namespace, build_evaluation):
                # one an evaluation hides is answered as one not found
                found = version if version.id and not (evaluation and evaluation.hides(version)) else None
                if found and force_reevaluate and not is_adding_all:  # recorded versions are kept, so they apply
                    found = self.get_recorded_system_version(_system, found)
                # unresolved is None here too, as a reference resolving the same URL itself would get
                _system_version_cache[f"{namespace or 'NONE'}-{_system}-NONE"] = found
                if found:
                    include_system_versions.append(found)
                    system_versions_held_apart = system_versions_held_apart or build_evaluation.holds_apart(
                        _system, found, namespace)
                else:
                    unresolved_system_versions.append({'url': _system, 'type': self.SYSTEM_VERSION_UNRESOLVED_TYPE})
        # the version parameters as FHIR's rules apply them: None without those rules, or without a parameter they
        # apply differently. system-version differs only when an entry doesn't resolve, or when two resolve to
        # different versions of one code system, or to versions the path below runs together, as it matches entries
        # to references by URL without version, or when one naming a canonical URL resolves to another repository
        # with it than a reference to the URL resolves to (ExpansionEvaluation.holds_apart)
        versions_by = {}
        for version in include_system_versions:
            for key in (version.repository_key, drop_version(version.uri)):
                versions_by.setdefault(key, set()).add(version.id)
        # one that falls back leaves references to their default under the rules too, as without them
        system_version_differs = any(entry['url'] not in falls_back for entry in unresolved_system_versions) or \
            system_versions_held_apart or any(len(ids) > 1 for ids in versions_by.values())
        version_rules = VersionRules.of(
            self, build_evaluation, system_version_differs, falls_back) if should_reevaluate else None
        value_set_versions = version_rules.value_set_versions if version_rules else (
            VersionRules.value_set_versions_of(self, build_evaluation) if should_reevaluate else None)
        pinned_wildcards = self.get_pinned_wildcard_versions(build_evaluation, owner_namespace) \
            if should_reevaluate else {}
        # under the rules, one that doesn't fall back counts where it decides a reference's version
        unresolved_repo_versions += [
            entry for entry in unresolved_system_versions if not version_rules or entry['url'] in falls_back]
        kept.version_rules = version_rules
        # while kept is on: (version, concepts) for each version the last reference get_ref_results took selected in;
        # and the versions it was evaluated in
        selection = []
        evaluated_in = []
        # how its value set references read their imports under FHIR's rules, made when one asks: one that reuses
        # saved results checks only for loops
        imports = None

        def get_imports(ref):
            nonlocal imports
            if not ref.valueset:
                return None
            if imports is None:
                imports = ValueSetImports(
                    build_evaluation, self.collection_version, self.parameters, evaluates=should_reevaluate,
                    falls_back=falls_back_in_imports) if build_evaluation.fhir_rules else False
            return imports or None

        def get_ref_system_version(ref):
            if ref.system:
                __cache_key = f"{ref.resolution_namespace or 'NONE'}-{ref.system}-{ref.version or 'NONE'}"
                if __cache_key not in _system_version_cache:
                    _system_version_cache[__cache_key] = ref.resolve_expression_system_version
                _version = _system_version_cache[__cache_key]
                if _version and resolve_by_resource_version and ref.can_resolve_to_repo_version_with_resource_version:
                    if _version.id not in _holding_versions_cache:
                        _holding_versions_cache[_version.id] = \
                            CollectionReference.get_repo_versions_holding_resource_versions(
                                pinned_refs, _version, code_batch.fhir_rules)
                    return ref.find_repo_version_with_resource_version(
                        _version, [*evaluated_system_versions, *locked_system_versions],
                        _holding_versions_cache[_version.id]) or _version
                return _version
            return None

        def get_ref_results(ref):   # pylint: disable=too-many-branches,too-many-locals
            nonlocal explicit_valueset_versions
            nonlocal explicit_system_versions
            nonlocal evaluated_system_versions
            nonlocal evaluated_valueset_versions
            nonlocal unresolved_repo_versions
            nonlocal should_reevaluate
            evaluated_entry_keys.update(self.get_unresolved_entry_keys_of(ref, should_reevaluate))
            if evaluation is not None:
                evaluation.check_deadline()
                ref.set_evaluation(evaluation)
                evaluated_refs.append(ref)
            if not ref.namespace and ref.collection_id == self.collection_version_id:
                ref.__dict__.setdefault('resolution_namespace', owner_namespace)
            ref_imports = get_imports(ref)
            if valueset_locks is not None or value_set_versions or ref_imports:
                ref.set_valueset_locks(valueset_locks, value_set_versions, ref_imports)
                valueset_locked_refs.append(ref)
            _explicit_valueset_versions, _evaluated_valueset_versions, _unresolved_valueset_versions = (
                ref.resolve_valueset_versions_with_unresolved)
            explicit_valueset_versions += _explicit_valueset_versions
            evaluated_valueset_versions += _evaluated_valueset_versions
            unresolved_repo_versions += _unresolved_valueset_versions
            if ref_imports:  # what the expansion's version parameters caused in imports evaluated again
                unresolved_repo_versions += ref_imports.entries_of(ref)
            ref_system_versions = []
            should_use_ref_system_version = True
            # under FHIR's rules, the parameter that decides its version (VersionRules); naming no
            # version that exists, it leaves the reference unresolved
            rule = version_rules.rule_for(ref) if version_rules else None
            if not version_rules:
                for _system_version in include_system_versions:
                    if ref.can_compute_against_system_version(_system_version):
                        ref_system_versions.append(_system_version)
                        should_use_ref_system_version = False
            if rule:
                should_use_ref_system_version = False
                if rule.version:
                    ref_system_versions.append(rule.version)
                else:
                    unresolved_repo_versions.append(ref.to_unresolved_system(rule.entry))

            pinned = pinned_wildcards.get(ref.system_repository) if ref.names_wildcard_version else None
            if should_use_ref_system_version and (wildcard_picks or pinned) and ref.names_wildcard_version and \
                    build_evaluation.fhir_rules:
                kept_pick = ref.get_kept_wildcard_version(pinned[1] if pinned else wildcard_picks)
                if kept_pick:
                    ref_system_versions.append(kept_pick)
                    should_use_ref_system_version = False
                elif pinned:  # the version it keeps is gone, or never matched it: never a newer one
                    unresolved_repo_versions.append(ref.to_unresolved_system(pinned[0]))
                    should_use_ref_system_version = False
            if should_use_ref_system_version:
                _system_version = get_ref_system_version(ref)
                if ref.is_versionless_expression and _system_version:
                    existing_evaluated_system_version = next(
                        (
                            _version for _version in evaluated_system_versions if drop_version(
                                _version.uri) == drop_version(_system_version.uri)
                         ),
                        None
                    )
                    if not existing_evaluated_system_version:
                        existing_evaluated_system_version = self.evaluated_source_versions.filter(
                            uri__startswith=drop_version(_system_version.uri), is_active=True, **lock_filters
                        ).order_by('-id').first()
                    if existing_evaluated_system_version:
                        _system_version = existing_evaluated_system_version
                if _system_version:
                    ref_system_versions.append(_system_version)
                elif ref.system:
                    unresolved_repo_versions.append(ref.to_unresolved_system())
            if ref_system_versions:
                ref_system_versions = list(set(ref_system_versions))
            if evaluation and ref.system and ref_system_versions and all(map(evaluation.hides, ref_system_versions)):
                # at request time, versions its caller can't view are answered as not found
                ref_system_versions = []
                unresolved_repo_versions.append(ref.to_unresolved_system())
            elif evaluation:
                ref_system_versions = [version for version in ref_system_versions if not evaluation.hides(version)]
            if version_rules:  # checked against the versions it uses, once those it may not view are left out
                unresolved_repo_versions += version_rules.failed_checks(ref, ref_system_versions)
            kept.meet(ref_system_versions)
            if kept.on and kept.is_edit and not should_reevaluate:
                # met just now, part-way through an edit: from here on its references are evaluated, as saved results
                # don't say which version selected what
                should_reevaluate = kept.reevaluating = True
            selection.clear()
            evaluated_in[:] = ref_system_versions
            if kept.on:
                ref._member_versions = kept  # pylint: disable=protected-access
                member_refs.append(ref)

            _concepts = Concept.objects.none()
            _mappings = Mapping.objects.none()

            ref.filter_versions = ref_system_versions
            unapplied_filters = ref.unapplied_filters
            if unapplied_filters:
                unresolved_repo_versions.append(ref.to_unresolved_filter())
            if ref.unapplied_valuesets:  # on an auto-generated expansion too, which reuses saved results
                ref.unresolved_reason = ref.unapplied_valuesets[0][1]
            elif unapplied_filters:
                ref.unresolved_reason = REFERENCE_FILTER_NOT_APPLIED
            if defers(ref):
                code_batch.add(ref, ref_system_versions)  # evaluated with the run of them it's in
                _concepts = None
            elif should_reevaluate or ref.may_hold_creator_results(ref_system_versions):
                # with no system, a reference evaluates against the value sets it names; one an auto-generated
                # expansion evaluates again in place of its saved results does too, as get_concepts would
                is_valueset_only = not ref.system and bool(ref.valueset) and (
                    use_any_lock or build_evaluation.fhir_rules or not should_reevaluate)
                # keeping versions apart, one with no system is evaluated in each version its first value set has
                # members in
                member_versions = kept.import_versions(ref) if kept.on and is_valueset_only and \
                    not ref.is_mapping else None
                for _system_version in ([None] if is_valueset_only else ref_system_versions) \
                        if member_versions is None else member_versions:
                    if ref.is_mapping:
                        _mappings = _mappings.union(ref.get_mappings(_system_version))
                    else:
                        if member_versions is None:
                            __concepts, __mappings = ref.get_concepts(_system_version)
                        else:
                            ref._member_version = _system_version  # pylint: disable=protected-access
                            __concepts, __mappings = ref.get_concepts(None)
                            ref._member_version = None  # pylint: disable=protected-access
                        if kept.on:
                            selection.append((_system_version, kept.wanted(__concepts, __mappings)[0]))
                        _concepts = Concept.objects.filter(
                            id__in=_concepts.union(__concepts).values_list('id', flat=True)
                        )
                        _mappings = _mappings.union(__mappings)
                    _mappings = Mapping.objects.filter(id__in=_mappings.values_list('id', flat=True))
                if resolve_by_resource_version and ref.is_resource_versioned and not ref.unapplied_valuesets and \
                        not ref.is_narrowed_away and not (_mappings if ref.is_mapping else _concepts).exists():
                    # no version of its source found: its own system entry says so, and health counts only that
                    unresolved_repo_versions.append(
                        ref.to_unresolved_resource_version(repository_not_found=not ref_system_versions))
                    ref.unresolved_reason = REFERENCE_VERSION_NOT_HELD
                    return kept.wanted(ref.concepts.filter(), ref.mappings.filter())
                _concepts, _mappings = kept.wanted(_concepts, _mappings)
                # an exclusion that leaves the members found keeps what's saved: without the rules that applies to all
                is_saved = should_write_back and ref.id and not kept.leaves_found(ref)
                if is_saved and (ref_system_versions or ref.system or is_valueset_only):
                    self.save_selected(ref, _concepts, _mappings, kept.only)
                    # in a system version its viewer can view, as a code reference is (CodeReferenceBatch.evaluate)
                    is_resolved = not ref.unapplied_valuesets and not unapplied_filters and (any(
                        ref.evaluation.can_view(version, ref) for version in ref_system_versions) or (
                        is_valueset_only and (_explicit_valueset_versions or _evaluated_valueset_versions)))
                    (resolved_ref_ids if is_resolved else unresolved_ref_ids).append(ref.id)
            elif ref.unapplied_valuesets or unapplied_filters:
                pass  # its saved results predate the rule: it adds or removes nothing
            else:
                _concepts, _mappings = kept.wanted(ref.concepts.filter(), ref.mappings.filter())
                # as a re-evaluation would mark it, so an auto-generated expansion reports it alike. If this expansion
                # never evaluated the version the reference names, holding nothing can mean only that
                if resolve_by_resource_version and ref.is_resource_versioned and \
                        not (_mappings if ref.is_mapping else _concepts).exists():
                    ref.unresolved_reason = REFERENCE_VERSION_NOT_HELD

            # a version a parameter decided is the expansion's choice, not the reference's
            if ref.is_versionless_expression or rule:
                evaluated_system_versions += ref_system_versions
            else:
                explicit_system_versions += ref_system_versions
                if ref.can_resolve_to_repo_version_with_resource_version:
                    pinned_system_versions.extend(ref_system_versions)
            return _concepts, _mappings

        def defers(ref):
            return should_reevaluate and ref.is_plain_code_reference

        # without an evaluation, its references and its code batch share the build's, as each would read OCL's toggle
        for ref in [*include_refs, *exclude_refs]:
            ref.default_to(build_evaluation)
        # told every code it will be given, so each source version is searched once, whatever runs they come in
        code_batch = CodeReferenceBatch(
            (ref for ref in [*include_refs, *exclude_refs] if ref.is_plain_code_reference), evaluation=build_evaluation)

        def apply_code_batch(include):
            """The run of code references deferred so far, applied together: before any other reference, which may
            read what's in the expansion by then, and once the last is evaluated"""
            nonlocal index_concepts
            results = code_batch.take()
            resolved, unresolved, changed = self.__apply_code_references(
                results, should_write_back, include, index, kept, code_batch)
            reserved.take_codes(results, code_batch, include)
            resolved_ref_ids.extend(resolved)
            unresolved_ref_ids.extend(unresolved)
            if index and changed:
                if include:
                    index_concepts = [*index_concepts, *changed]
                else:
                    self.__index_excluded('concept', changed)

        added_mappings = set()
        try:
            for reference in include_refs:
                reference.unresolved_reason = None
                if not defers(reference):
                    apply_code_batch(include=True)
                concepts, mappings = get_ref_results(reference)
                if concepts is None:
                    continue  # in the code batch
                if should_reevaluate:
                    reserved.take_whole(reference, evaluated_in, include=True)
                if kept.on and not reference.is_mapping:
                    concepts_updated = kept.include(selection, self.apply_parameters)
                else:
                    concepts_updated = self.__include_resources(self.concepts, concepts, True)
                    kept.capture(evaluated_in, concepts_updated)
                if index and concepts_updated is not False:
                    index_concepts = [*index_concepts, *concepts_updated.values_list('id', flat=True)]
                mappings_updated = self.__include_resources(self.mappings, mappings, False)
                if mappings_updated is not False:
                    added_mappings |= {mapping.versioned_object_id for mapping in mappings_updated}
                # False: it found nothing; an empty queryset: the expansion's parameters excluded all it found.
                # exists() runs no query: rel.add in __include_resources already fetched these rows
                found = [updated for updated in (concepts_updated, mappings_updated) if updated is not False]
                if not reference.unresolved_reason and not any(updated.exists() for updated in found):
                    reference.unresolved_reason = REFERENCE_EXCLUDED_BY_PARAMETERS if found else REFERENCE_FOUND_NOTHING
                if index and mappings_updated is not False:
                    index_mappings = [*index_mappings, *mappings_updated.values_list('id', flat=True)]
                if kept.is_add and not should_reevaluate:
                    reserved.take_saved(reference, evaluated_in, include=True)
            apply_code_batch(include=True)

            for reference in exclude_refs:
                if not defers(reference):
                    apply_code_batch(include=False)
                concepts, mappings = get_ref_results(reference)
                if concepts is None:
                    continue  # in the code batch
                if should_reevaluate:
                    reserved.take_whole(reference, evaluated_in, include=False)
                elif kept.is_add:
                    reserved.take_saved(reference, evaluated_in, include=False)
                if kept.on and not reference.is_mapping:
                    concepts_updated = kept.exclude(reference, selection)
                else:
                    concepts_updated = self.__exclude_resources(
                        reference, self.concepts, kept.brought_in(reference, concepts), Concept)
                if kept.leaves_found(reference):
                    mappings = mappings.filter(versioned_object_id__in=added_mappings)
                mappings_updated = self.__exclude_resources(reference, self.mappings, mappings, Mapping)
                if index:
                    if concepts_updated is not False:
                        self.__index_excluded('concept', list(concepts_updated.values_list('id', flat=True)))
                    if mappings_updated is not False:
                        self.__index_excluded('mapping', list(mappings_updated.values_list('id', flat=True)))
            apply_code_batch(include=False)

        finally:
            for reference in valueset_locked_refs:
                # so the caller's references resolve as they did before
                reference.set_valueset_locks(None)
            for reference in evaluated_refs:
                reference.set_evaluation(None)
            for reference in member_refs:
                reference._member_versions = None  # pylint: disable=protected-access
        CollectionReference.objects.filter(id__in=resolved_ref_ids).update(last_resolved_at=timezone.now())
        CollectionReference.objects.filter(id__in=unresolved_ref_ids).update(last_resolved_at=None)
        self.explicit_collection_versions.add(*compact(explicit_valueset_versions))
        self.explicit_source_versions.add(*compact(explicit_system_versions))
        if kept_valueset_locks is None or keep_locks:
            self.evaluated_collection_versions.add(*compact(evaluated_valueset_versions))
        else:
            # replaced only now, so a build that fails first leaves the expansion the locks it was created with
            self.evaluated_collection_versions.set(compact(evaluated_valueset_versions))
        self.evaluated_source_versions.add(*compact(evaluated_system_versions))
        if keep_locks and kept.on:
            # rebuilt from all its references: a lock none of them used goes, as it would count as a version in use. One
            # that only concept or mapping versions were found by was used, unless others took another of its source
            others = {version.repository_key for version in compact(evaluated_system_versions)}
            self.evaluated_collection_versions.set(compact(evaluated_valueset_versions))
            self.evaluated_source_versions.set([*compact(evaluated_system_versions), *(
                version for version in locked_system_versions
                if version in pinned_system_versions and version.repository_key not in others)])
        # merged into the stored row, not this copy, so what a delete dropped meanwhile stays dropped
        stored_unresolved_repo_versions = list(Expansion.objects.filter(id=self.id).values_list(
            'unresolved_repo_versions', flat=True).first() or [])
        self.unresolved_repo_versions = self.merge_unresolved_entries(
            [] if force_reevaluate and is_adding_all else stored_unresolved_repo_versions,
            unresolved_repo_versions, evaluated_entry_keys)
        if self.unresolved_repo_versions != stored_unresolved_repo_versions:
            # only this field: a whole-row save from a copy loaded during a build would restore is_processing
            self.save(update_fields=['unresolved_repo_versions', 'updated_at'])
            if not is_request_time:
                # health counts these entries, and an add that accepted no reference doesn't mark it otherwise
                Expansion.mark_health_not_current([self.id])
        if kept.on:
            kept.dedupe()
            self.__dedupe_mappings()
        else:
            self.dedupe_resources()
        reserved.save()  # after the dedupe: with versionsMatch true, its codes are ranked with the concept members
        self.record_supplements(build_evaluation)
        kept.finish()
        if kept.rebuild:
            # a new one that started from saved results, which don't say which version selected what: rebuilt, with its
            # version locks, from the references it was given
            self.seed_children(index=index, force_reevaluate=True, evaluation=evaluation, keep_locks=True,
                               references=[*include_refs, *exclude_refs])
            return
        if force_reevaluate and is_adding_all:
            # rebuilt without the deleted locks, so it no longer stands on them; cleared only once that's done
            self.deleted_locked_repo_versions = []
            Expansion.objects.filter(id=self.id).update(deleted_locked_repo_versions=[])
        if index:
            member_concept_ids = set(self.concepts.values_list('id', flat=True))
            member_mapping_ids = set(self.mappings.values_list('id', flat=True))
            candidate_concept_ids = set(index_concepts)
            candidate_mapping_ids = set(index_mappings)
            self.index_resources(
                list(candidate_concept_ids & member_concept_ids), list(candidate_mapping_ids & member_mapping_ids))
            # rows that left the expansion (dedupe or re-evaluate) are re-indexed from the DB to drop the tags
            self.full_index_resources(
                list((candidate_concept_ids | previous_concept_ids) - member_concept_ids),
                list((candidate_mapping_ids | previous_mapping_ids) - member_mapping_ids)
            )

    @staticmethod
    def full_index_resources(concept_ids, mapping_ids):
        for resource, ids in (('concept', concept_ids), ('mapping', mapping_ids)):
            if ids:
                filters = {'id__in': ids}
                if get(settings, 'TEST_MODE', False):
                    batch_index_resources(resource, filters)
                else:
                    batch_index_resources.apply_async((resource, filters), queue='indexing', permanent=False)

    def dedupe_resources(self):
        self.__dedupe_concepts()
        self.__dedupe_mappings()

    def __dedupe_concepts(self):
        self.concepts.set(self.concepts.order_by('versioned_object_id', '-id').distinct('versioned_object_id'))

    def __dedupe_mappings(self):
        self.mappings.set(self.mappings.order_by('versioned_object_id', '-id').distinct('versioned_object_id'))

    def __apply_code_references(  # pylint: disable=too-many-locals,too-many-arguments
            self, results, should_write_back, include, index, kept, batch):
        """Code references a CodeReferenceBatch (`batch`) evaluated, written back and included, or excluded, as each
        would be on its own: (ids of those resolved, of those not, of the concepts to index: included, or excluded).
        `kept`: the build's MemberVersions, which records each version's members, and takes exclusions when on"""
        resolved, unresolved = [], []
        results = [(reference, versions, kept.wanted_ids(concept_ids)) for reference, versions, concept_ids in results]
        for reference, versions, concept_ids in results:
            if should_write_back and reference.id and not kept.leaves_found(reference):
                self.save_selected(reference, concept_ids, [], kept.only)
                (resolved if versions else unresolved).append(reference.id)
        found = set().union(*(concept_ids for _, _, concept_ids in results))
        if not include and kept.on:  # each as an exclusion of what it names (MemberVersions)
            return resolved, unresolved, kept.exclude_found(results, batch)
        if not include:  # every version of what they found goes
            found = set().union(*(kept.brought_in_ids(reference, concept_ids) for reference, _, concept_ids in results))
            excluded = set(Concept.objects.filter(versioned_object_id__in=Concept.objects.filter(
                id__in=found).values('versioned_object_id')).values_list('id', flat=True)) if found else set()
            if excluded:
                self.concepts.remove(*excluded)
            return resolved, unresolved, excluded
        # parameters that read what's in the expansion so far apply reference by reference, as they did
        reads_members = ExpansionParameters(self.parameters).reads_members
        to_index = set()
        for run in [[result] for result in results] if reads_members else [results]:
            found = set().union(*(concept_ids for _, _, concept_ids in run))
            queryset = self.apply_parameters(Concept.objects.filter(id__in=found), True) if found else None
            included = set(queryset.values_list('id', flat=True)) if found else set()
            if included:
                self.concepts.add(*included)
            if included:
                kept.record_found(run, included, batch)
            if index and reads_members and found:
                # as one at a time, its query re-read once added: such a parameter can now exclude what it let in
                to_index |= set(queryset.values_list('id', flat=True))
            else:
                to_index |= included
            for reference, _, concept_ids in run:
                if not reference.unresolved_reason and not concept_ids & included:
                    reference.unresolved_reason = \
                        REFERENCE_EXCLUDED_BY_PARAMETERS if concept_ids else REFERENCE_FOUND_NOTHING
        return resolved, unresolved, to_index

    @staticmethod
    def __index_excluded(resource, ids):
        filters = {'id__in': sorted(ids)}  # a list: the task's arguments are sent as JSON
        if get(settings, 'TEST_MODE', False):
            batch_index_resources(resource, filters)
        else:
            batch_index_resources.apply_async((resource, filters), queue='indexing', permanent=False)

    def __include_resources(self, rel, resources, is_concept_queryset):
        resources_updated = False
        if resources.exists():
            resources_updated = self.apply_parameters(resources, is_concept_queryset)
            rel.add(*resources_updated)
        return resources_updated

    @staticmethod
    def __exclude_resources(ref, rel, resources, klass):
        resources_updated = False
        if resources.exists():
            if ref.resource_version:
                resources_updated = resources
                rel.remove(*resources)
            else:
                resources_updated = klass.objects.filter(
                    versioned_object_id__in=resources.values_list('versioned_object_id', flat=True))
                rel.remove(*resources_updated)
        return resources_updated

    def index_resources(self, concepts, mappings):
        if concepts:
            self.index_concepts(concepts)
        if mappings:
            self.index_mappings(mappings)

    def pin_wildcard_parameters(self, parameters):
        """
        A new version's `parameters`, copied from this (HEAD's) expansion, with each wildcard entry of system-version,
        force-system-version and default-valueset-version swapped for the version this expansion used for its
        repository, so an expansion built with lock gives the same members on a rebuild. check-system-version
        stays as written: it checks, and the system-version entry the lock writes decides before it. Only under FHIR's
        rules, where a wildcard names versions, which is asked only when an entry has one.
        """
        from core.sources.models import Source
        namespace = self.get_system_version_namespace(self.collection_version.parent_url)
        pinned = dict(parameters)
        evaluation = None
        for key, value in parameters.items():
            name = key.replace(' ', '') if isinstance(key, str) else key
            entries = ExpansionParameters.entries_of(value)
            if name not in (ExpansionParameters.INCLUDE_SYSTEM, FORCE_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION) or \
                    not any(is_version_wildcard(decode_string(split_canonical(entry)[1] or '')) for entry in entries):
                continue
            evaluation = evaluation or ExpansionEvaluation()
            if not evaluation.fhir_rules:
                return parameters
            klass, used = (Collection, self.evaluated_collection_versions) if name == DEFAULT_VALUESET_VERSION else (
                Source, self.evaluated_source_versions)
            used = list(used.filter(is_active=True).order_by('-id'))
            pinned[key] = ','.join(self.pin_entry(entry, klass, used, namespace, evaluation) for entry in entries)
        return pinned

    @staticmethod
    def pin_entry(entry, klass, used, namespace, evaluation):  # pylint: disable=too-many-arguments
        """A parameter entry naming a wildcard as the version of `used` (the versions an expansion used) in its
        repository that the wildcard names; as it is when it names none"""
        url, spec = split_canonical(entry)
        spec = decode_string(spec or '')
        if not is_version_wildcard(spec):
            return entry
        repository = evaluation.repository_of(klass, url, namespace)
        version = next((version for version in used if version.repository_key == repository and version_matches(
            spec, version.version)), None)
        return f"{url}|{encode_string(version.version, safe='')}" if version else entry  # read back decoded

    _falls_back = None  # build_at_request_time's

    @property
    def unresolved_by_parameters(self):
        """The unresolved entries of its own references (not of those in value sets they import) whose version a
        parameter's entry decided, naming none that existed"""
        return [entry for entry in self.unresolved_repo_versions or []
                if entry.get('type') == 'reference.system' and entry.get('parameter') and not entry.get('via')]

    @property
    def system_versions_that_fall_back(self):
        """
        Built with lock, its system-version is the lock: the entries that leave a reference to its default when they
        don't resolve, under FHIR's rules too, as their version was deleted since. All but those that left one
        unresolved when it was last built (or HEAD's was, when it was created): they named a version that never existed,
        and still give it what HEAD has. Not read from deleted_locked_repo_versions, which a rebuild clears.
        An import evaluated again is given them, as its importer's entries aren't its lock (falls_back_in).
        """
        if self._falls_back is not None:
            return self._falls_back
        if self.built_with != VERSION_EXPANSION_LOCK:
            return set()
        return set(ExpansionParameters.entries_of(ExpansionParameters.get_system_version(self.parameters))) - {
            entry['parameter'] for entry in self.unresolved_by_parameters}

    def get_parameters_to_recreate(self):
        """Its parameters with each repository version it resolved to named, so an expansion built from them alone gives
        its members: system-version, default-valueset-version, and under FHIR's rules force-system-version or
        wildcard-system-version for wildcard references too. A version deleted since is named all the same, so it's
        reported unresolved"""
        parameters = ExpansionParameters.normalize_keys(dict(self.parameters or {}))
        evaluation = ExpansionEvaluation()
        namespace = self.get_system_version_namespace(self.collection_version.parent_url)
        force, wildcard = self.get_wildcard_pick_parameters(namespace, evaluation)
        for name, value in (
                (ExpansionParameters.INCLUDE_SYSTEM, self.get_locked_system_version_parameter(namespace, evaluation)),
                (DEFAULT_VALUESET_VERSION, self.get_locked_valueset_version_parameter(namespace, evaluation)),
                (FORCE_SYSTEM_VERSION, force), (WILDCARD_SYSTEM_VERSION, wildcard)):
            if value:
                parameters[name] = value
        return self.pin_wildcard_parameters(parameters)

    @staticmethod
    def get_version_entry(version, namespace, evaluation):
        """A version parameter's entry naming a repo version: by its canonical URL if that resolves to it, else by its
        repository's URL"""
        label = encode_string(version.version, safe='')  # read back decoded, as pin_entry writes it
        if version.canonical_url:
            entry = f"{version.canonical_url}|{label}"
            url, named_version = ExpansionEvaluation.split_version(entry)
            if evaluation.resolve(type(version), url, namespace, named_version)[0].id == version.id:
                return entry
        return f"{version.versioned_object_url}|{label}"

    def get_deleted_lock_entries(self, klass, named, namespace, evaluation):
        """An entry for each version of klass it locked that's been deleted since, in a repository not in `named`"""
        entries = []
        for lock in self.deleted_locked_repo_versions or []:
            repository = evaluation.repository_of(klass, lock.get('repo_url') or '', namespace)
            if lock.get('type') != klass.OBJECT_TYPE or not repository or repository in named:
                continue
            named.add(repository)
            entries.append(f"{lock['repo_url']}|{encode_string(lock['version'], safe='')}")
        return entries

    def pin_floating_entries(self, entries, klass, used, namespace, evaluation):  # pylint: disable=too-many-arguments
        """Each entry naming no version, or a wildcard, swapped for the version of its repository among `used` (the
        versions this expansion used) that it resolved to, whichever rules apply, so it doesn't move to a newer one.
        As it is when it used none: or several, for an entry naming no version"""
        pinned = []
        for entry in entries:
            spec = self.get_floating_spec(entry)
            if spec is False or is_unreadable_canonical(entry):
                pinned.append(entry)
                continue
            repository = evaluation.repository_of(klass, entry, namespace)
            candidates = [version for version in used if version.repository_key == repository and (
                spec is None or version_matches(spec, version.version))] if repository else []
            pick = candidates[0] if candidates and (spec is not None or len(candidates) == 1) else None
            pinned.append(self.get_version_entry(pick, namespace, evaluation) if pick else entry)
        return pinned

    @staticmethod
    def get_floating_spec(entry):
        """None for a version parameter entry naming no version, its wildcard for one naming one, else False"""
        url, named = ExpansionEvaluation.split_version(entry)
        if named is None and not is_canonical_uri(url):  # an OCL path names its version in the path
            path = url if url.endswith('/') else url + '/'
            named = path[len(drop_version(path)):].strip('/') or None
        if named is None:
            return None
        named = decode_string(named)
        return named if is_version_wildcard(named) else False

    def get_locked_system_version_parameter(self, namespace, evaluation):
        """This expansion's system-version, plus each source it locked that the parameter doesn't name yet. Entries
        resolve in the owner's namespace, as the expansion built from them will."""
        from core.sources.models import Source
        value = str(ExpansionParameters.get_system_version(self.parameters) or '')
        used = list(self.evaluated_source_versions.order_by('-id'))
        entries = self.pin_floating_entries(ExpansionParameters.entries_of(value), Source, used, namespace, evaluation)
        named = {evaluation.repository_of(Source, entry, namespace)
                 for entry in entries if not is_unreadable_canonical(entry)} - {None}
        for version in used:
            if version.repository_key not in named:
                named.add(version.repository_key)
                entries.append(self.get_version_entry(version, namespace, evaluation))
        locked = ','.join([*entries, *self.get_deleted_lock_entries(Source, named, namespace, evaluation)])
        # as on expansion create, one version per source: never add a conflict its own parameter doesn't have
        if set(self.get_system_version_conflicts(locked, namespace)) - set(
                self.get_system_version_conflicts(value, namespace)):
            return value
        return locked

    def get_locked_valueset_version_parameter(self, namespace, evaluation):
        """Its default-valueset-version, plus each value set it locked that the parameter doesn't name yet: both rules
        apply it"""
        value = str(ExpansionParameters.normalize_keys(self.parameters or {}).get(DEFAULT_VALUESET_VERSION) or '')
        used = list(self.evaluated_collection_versions.order_by('-id'))
        entries = self.pin_floating_entries(
            ExpansionParameters.entries_of(value), Collection, used, namespace, evaluation)
        named = {evaluation.repository_of(Collection, entry, namespace) for entry in entries} - {None}
        for version in used:
            if version.repository_key not in named:
                named.add(version.repository_key)
                entries.append(self.get_version_entry(version, namespace, evaluation))
        return ','.join([*entries, *self.get_deleted_lock_entries(Collection, named, namespace, evaluation)])

    def get_wildcard_pick_parameters(self, namespace, evaluation):
        """Its force-system-version and wildcard-system-version, plus, under FHIR's rules, for each code system its
        wildcard references name, the versions they picked: a reference's own version wins over system-version, so
        force-system-version pins a pick that's the only version its references to the code system used, and
        wildcard-system-version one used beside others, as forcing it would move those too"""
        parameters = ExpansionParameters.normalize_keys(self.parameters or {})
        force, wildcard = (
            str(parameters.get(name) or '') for name in (FORCE_SYSTEM_VERSION, WILDCARD_SYSTEM_VERSION))
        if not evaluation.fhir_rules:  # before its references are read: a HEAD can have a great many
            return force, wildcard
        references = [reference for reference in self.collection_version.references.filter(system__isnull=False)
                      if not reference.resource_version]
        if not any(reference.names_wildcard_version for reference in references):
            return force, wildcard
        from core.sources.models import Source
        force_entries = ExpansionParameters.entries_of(force)
        wildcard_entries = ExpansionParameters.entries_of(wildcard)
        named = {evaluation.repository_of(Source, entry, namespace) for entry in force_entries + wildcard_entries}
        used = self.get_versions_used_by(references, evaluation)
        picks = self.get_wildcard_picks_of(references, evaluation)
        for repository in {reference.system_repository for reference in references
                           if reference.names_wildcard_version} - (named - {None}):
            versions = used.get(repository, set())
            if len(versions) == 1 and None not in versions:
                force_entries.append(self.get_version_entry(versions.pop(), namespace, evaluation))
            else:
                wildcard_entries += [
                    self.get_version_entry(pick, namespace, evaluation) for pick in picks.get(repository, [])]
        return ','.join(force_entries), ','.join(wildcard_entries)

    def get_wildcard_picks_of(self, references, evaluation):
        """{repository: the versions its wildcard references picked}, oldest first"""
        explicit = list(self.explicit_source_versions.all())
        picks = {}
        for reference in references:
            if reference.names_wildcard_version:
                reference.set_evaluation(evaluation)
                pick = reference.get_kept_wildcard_version(explicit)
                if pick and pick not in picks.setdefault(reference.system_repository, []):
                    picks[reference.system_repository].append(pick)
        return {repository: sorted(versions, key=lambda version: version.id) for repository, versions in picks.items()}

    def get_pinned_wildcard_versions(self, evaluation, namespace):
        """Under FHIR's rules, {repository: (entry, the versions wildcard-system-version names there)}: a version
        that doesn't exist is left out, so a wildcard reference pinned to it is unresolved"""
        entries = ExpansionParameters.entries_of(
            ExpansionParameters.normalize_keys(self.parameters or {}).get(WILDCARD_SYSTEM_VERSION))
        if not entries or not evaluation.fhir_rules:
            return {}
        from core.sources.models import Source
        pinned = {}
        for entry in entries:
            if is_unreadable_canonical(entry):
                continue
            url, spec = split_canonical(entry)
            version, _ = evaluation.resolve(Source, url, namespace, spec)
            repository = version.repository_key if version.id else evaluation.repository_of(Source, url, namespace)
            if repository:
                versions = pinned.setdefault(repository, (entry, []))[1]
                if version.id:
                    versions.append(version)
        return pinned

    def get_versions_used_by(self, references, evaluation):
        """{repository: the source versions these references used in it, None for one it holds none for}: a wildcard's
        pick, the version one names, or the lock of one naming none. Each is left under the evaluation"""
        explicit = list(self.explicit_source_versions.all())
        evaluated = list(self.evaluated_source_versions.order_by('-id'))
        used = {}
        for reference in references:
            reference.set_evaluation(evaluation)
            repository = reference.system_repository
            if reference.names_wildcard_version:
                version = reference.get_kept_wildcard_version(explicit)
            else:
                _, spec = ExpansionEvaluation.split_version(reference.system, reference.version)
                held = evaluated if reference.is_versionless_expression else [
                    version for version in explicit if version.version == decode_string(spec or '')]
                version = next((version for version in held if version.repository_key == repository), None)
            used.setdefault(repository, set()).add(version)
        return used

    REPLACE_HEAD_ROWS_BATCH_SIZE = 10000

    @staticmethod
    def get_latest_version_ids(klass, versioned_object_ids):
        """{versioned object id: its latest resource version's id}, read through the partial index on latest rows"""
        return dict(klass.objects.filter(
            versioned_object_id__in=versioned_object_ids, is_active=True, is_latest_version=True
        ).exclude(id=F('versioned_object_id')).order_by('versioned_object_id', '-created_at', '-id').distinct(
            'versioned_object_id').values_list('versioned_object_id', 'id'))

    @classmethod
    def replace_head_rows(cls, rows, owner, field, klass):
        """Points rows at each HEAD resource's latest resource version, dropping rows that already hold it"""
        last_id = 0
        while True:
            batch = list(rows.filter(**{f'{field}_id': F(f'{field}__versioned_object_id')}, id__gt=last_id).order_by(
                'id').values_list('id', f'{owner}_id', f'{field}_id')[:cls.REPLACE_HEAD_ROWS_BATCH_SIZE])
            if not batch:
                break
            last_id = batch[-1][0]
            latest = cls.get_latest_version_ids(klass, {head_id for _, _, head_id in batch})
            # duplicates matched here, not with a correlated EXISTS, which runs once per pair of an owner's rows
            held = set(rows.filter(**{f'{field}_id__in': set(latest.values())}).values_list(
                f'{owner}_id', f'{field}_id'))
            duplicate_ids, updates = [], []
            for row_id, owner_id, head_id in batch:
                if head_id not in latest:
                    continue
                if (owner_id, latest[head_id]) in held:
                    duplicate_ids.append(row_id)
                else:
                    updates.append(rows.model(id=row_id, **{f'{field}_id': latest[head_id]}))
                    held.add((owner_id, latest[head_id]))
            if duplicate_ids:
                rows.model.objects.filter(id__in=duplicate_ids)._raw_delete(rows.db)  # pylint: disable=protected-access
            rows.model.objects.bulk_update(updates, [field], batch_size=1000)
            if len(batch) < cls.REPLACE_HEAD_ROWS_BATCH_SIZE:
                break

    @classmethod
    def replace_head_memberships(cls, expansion):
        """Its memberships of HEAD concepts point at each one's latest concept version, as replace_head_rows points its
        members, in the same source version; one that version already holds goes"""
        memberships = ConceptMembership.objects.filter(expansion_id=expansion.id)
        last_id = 0
        while True:
            batch = list(memberships.filter(concept_id=F('concept__versioned_object_id'), id__gt=last_id).order_by(
                'id').values_list('id', 'concept_id', 'source_version_id')[:cls.REPLACE_HEAD_ROWS_BATCH_SIZE])
            if not batch:
                break
            last_id = batch[-1][0]
            latest = cls.get_latest_version_ids(Concept, {head_id for _, head_id, _ in batch})
            held = set(memberships.filter(concept_id__in=set(latest.values())).values_list(
                'concept_id', 'source_version_id'))
            duplicate_ids, updates = [], []
            for row_id, head_id, version_id in batch:
                if head_id not in latest:
                    continue
                if (latest[head_id], version_id) in held:
                    duplicate_ids.append(row_id)
                else:
                    updates.append(ConceptMembership(id=row_id, concept_id=latest[head_id]))
                    held.add((latest[head_id], version_id))
            memberships.filter(id__in=duplicate_ids).delete()
            ConceptMembership.objects.bulk_update(updates, ['concept'], batch_size=1000)
            if len(batch) < cls.REPLACE_HEAD_ROWS_BATCH_SIZE:
                break

    def seed_children(  # pylint: disable=too-many-arguments
            self, index=True, force_reevaluate=False, evaluation=None, keep_locks=False, references=None):
        """Builds it from its collection version's references (or those given)"""
        version = self.collection_version
        is_request_time = bool(evaluation and evaluation.is_request_time)
        index = index and not is_request_time
        if force_reevaluate and not is_request_time:
            # whatever the toggle, so a row stored current before isn't left so; the build computes it once it ends
            Expansion.mark_health_not_current([self.id])
        # one built as a release's (built_with) is built and rebuilt so, whatever the toggle or default expansion is
        # now: HEAD rows swapped for resource versions and cascades without a cap
        swap_head = not version.is_head and bool(self.built_with) and (force_reevaluate or not is_request_time)
        previous_concept_ids = set(self.concepts.values_list('id', flat=True)) if swap_head and index else set()
        previous_mapping_ids = set(self.mappings.values_list('id', flat=True)) if swap_head and index else set()
        # in the order they were added, which its exclusions are evaluated in (and resolved-repo-updates predicts)
        references = version.references.order_by('id') if references is None else references
        if swap_head:
            references = list(references.all() if isinstance(references, models.Manager) else references)
            for reference in references:
                reference._async = True  # pylint: disable=protected-access
        self.add_references(
            references=references,
            index=index and not swap_head,
            is_adding_all=True,
            force_reevaluate=force_reevaluate,
            evaluation=evaluation,
            keep_locks=keep_locks
        )
        if swap_head:
            # the version's references follow its default expansion
            version.replace_head_resources(self, references=self.is_default and not is_request_time)
            if index:
                concept_ids = set(self.concepts.values_list('id', flat=True))
                mapping_ids = set(self.mappings.values_list('id', flat=True))
                self.index_resources(list(concept_ids), list(mapping_ids))
                self.full_index_resources(
                    list(previous_concept_ids - concept_ids), list(previous_mapping_ids - mapping_ids))
        if force_reevaluate and index and self.build_failed_at:
            # the failed build cleared members without reindexing them, and the ids it would have used are gone
            self.reindex_former_members()

    def reindex_former_members(self):
        """Reindexes the concepts and mappings the index still tags with this expansion that are no longer members"""
        from core.concepts.documents import ConceptDocument
        from core.mappings.documents import MappingDocument
        concept_ids, mapping_ids = (
            list(tagged_ids - set(members.values_list('id', flat=True))) if tagged_ids else []
            for tagged_ids, members in (
                (self.get_ids_tagged_in_index(ConceptDocument), self.concepts),
                (self.get_ids_tagged_in_index(MappingDocument), self.mappings),
            )
        )
        self.full_index_resources(concept_ids, mapping_ids)

    def get_ids_tagged_in_index(self, document):
        search = document.search().filter('term', expansion_url=self.uri).source(False)
        return {int(hit.meta.id) for hit in search.scan()}

    @classmethod
    def get_unresolved_entry_key(cls, entry):
        entry_type = entry.get('type')
        if entry.get('via'):  # met evaluating an import again: decided by the references naming that value set
            return entry_type, 'via', entry['via'], (entry.get('via_path') or [[None, None]])[0][1]
        if entry_type == cls.SYSTEM_VERSION_UNRESOLVED_TYPE:
            return (entry_type,)
        if entry_type == 'reference.system':
            return entry_type, entry.get('url'), entry.get('version') or None
        if entry_type == UNRESOLVED_FILTER_TYPE:  # an include and an exclusion can build one expression
            return entry_type, entry.get('url'), entry.get('include', True)
        return entry_type, entry.get('url')

    @staticmethod
    def get_unresolved_entry_keys_of(reference, is_reevaluating):
        """The unresolved entry keys a reference's evaluation decides, whether it resolves them or not"""
        keys = {('reference.valueset', valueset) for valueset in reference.valueset or []}
        if is_reevaluating:
            keys.update(
                (entry_type, 'via', valueset, reference.resolution_namespace) for valueset in reference.valueset or []
                for entry_type in PROPAGATED_TYPES)
        keys.add((UNRESOLVED_FILTER_TYPE, reference.expression, reference.include))
        if reference.system:
            keys.add(('reference.system', reference.system, reference.version or None))
        if is_reevaluating:
            keys.add((UNRESOLVED_RESOURCE_VERSION_TYPE, reference.expression))
            keys.add((VERSION_CHECK_FAILED_TYPE, reference.expression))
        return keys

    @classmethod
    def merge_unresolved_entries(cls, existing, found, evaluated_keys):
        """Earlier entries in place, each this add evaluated replaced by what it found for it now, then the new
        ones, without duplicates"""
        found_by_key = {}
        for entry in found:
            found_by_key.setdefault(cls.get_unresolved_entry_key(entry), []).append(entry)
        merged, placed = [], set()
        for entry in existing:
            key = cls.get_unresolved_entry_key(entry)
            if key not in evaluated_keys:
                merged.append(entry)
            elif key not in placed:
                placed.add(key)
                merged += found_by_key.get(key, [])
        for key, entries in found_by_key.items():
            if key not in placed:
                merged += entries
        unique, seen = [], set()
        for entry in merged:
            # a version of None and of '' name the same lookup, as the entry key treats them
            identity = json.dumps(
                {**entry, 'version': entry.get('version') or None} if 'version' in entry else entry,
                sort_keys=True, default=str)
            if identity not in seen:
                seen.add(identity)
                unique.append(entry)
        return unique

    def drop_unresolved_entries_of_deleted_references(self):
        """A deleted reference's unresolved entries go with it, so deleting it clears what it left unresolved. The
        expansion parameters' own entries stay"""
        entries = self.unresolved_repo_versions or []
        if not entries:
            return
        named, named_systems = set(), set()
        for system, version, expression, valuesets in self.collection_version.references.values_list(
                'system', 'version', 'expression', 'valueset'):
            named.update(compact([expression, *(valuesets or [])]))
            if system:
                named_systems.add((system, version or None))

        def is_named(entry):
            if entry.get('via'):  # met evaluating that value set again
                return entry['via'] in named
            # a system entry records the version it named, so two references to one system at two versions differ
            if entry.get('type') == 'reference.system':
                return (entry.get('url'), entry.get('version') or None) in named_systems
            return entry.get('url') in named
        kept = [
            entry for entry in entries if not str(entry.get('type') or '').startswith('reference.') or is_named(entry)]
        if len(kept) != len(entries):
            Expansion.objects.filter(id=self.id).update(unresolved_repo_versions=kept)
            self.unresolved_repo_versions = kept

    def wait_until_processed(self):  # pragma: no cover
        """Raises TimeoutError, which fails its export, if it's still processing after EXPORT_EXPANSION_WAIT_SECONDS"""
        deadline = time.monotonic() + settings.EXPORT_EXPANSION_WAIT_SECONDS
        processing = self.is_processing
        while processing:
            if time.monotonic() >= deadline:
                raise TimeoutError(EXPANSION_WAIT_TIMED_OUT.format(self.uri, settings.EXPORT_EXPANSION_WAIT_SECONDS))
            print("Expansion is still processing, sleeping for 5 secs...")
            time.sleep(5)
            try:
                self.refresh_from_db()
            except Expansion.DoesNotExist:
                print("Expansion no longer exists, exiting wait loop.")
                return
            processing = self.is_processing
            if not processing:
                print("Expansion processed, waking up...")

    def calculate_uri(self):
        version = self.collection_version
        if version.is_head:
            return self.collection_version.uri + f'HEAD/expansions/{self.mnemonic}/'
        return self.collection_version.uri + f'expansions/{self.mnemonic}/'

    def clean(self):
        self.parameters = ExpansionParameters.normalize_keys(self.parameters)
        if not self.parameters or self.parameters == default_expansion_parameters():
            self.parameters = {}
        if not self.unresolved_repo_versions:
            self.unresolved_repo_versions = []

        super().clean()

    @classmethod
    def persist(cls, index, **kwargs):  # pylint: disable=too-many-locals
        sync = kwargs.pop('sync', False)
        claim_default = kwargs.pop('claim_default', False)
        replaces_default = kwargs.pop('replaces_default', None)
        auto_mnemonic = kwargs.pop('auto_mnemonic', None)
        force_reevaluate = kwargs.pop('force_reevaluate', False)
        expansion = cls(**kwargs)
        expansion.is_automatic = bool(auto_mnemonic)
        expansion.set_built_as_release()
        builds_now = get(settings, 'TEST_MODE', False) or sync
        # a seed's build is recorded as queued under this lock, however it's queued: another seed waits for that record,
        # or for this one to be gone. The toggle is read inside it, so seeds on either side of a switch take turns too
        waits_for_dispatch = auto_mnemonic and not builds_now and not transaction.get_connection().in_atomic_block
        dispatch_lock = job_lock(f'Expansion.dispatch.{expansion.collection_version_id}') if waits_for_dispatch \
            else nullcontext()
        with dispatch_lock, transaction.atomic():  # the atomic block ends first, running queue_build
            queues_in_transaction = not builds_now and cls.is_build_queued_in_transaction()
            existing = expansion.take_mnemonic(auto_mnemonic)
            if existing:
                return existing
            is_unnamed = not expansion.mnemonic
            if is_unnamed:
                expansion.mnemonic = generate_temp_version()
            expansion.is_processing = True
            expansion.clean()
            expansion.full_clean()
            expansion.save()
            if is_unnamed and expansion.id:
                expansion.mnemonic = expansion.get_id_mnemonic()
                expansion.save()
            if claim_default:
                # before seeding, so the seed knows it builds the version's default expansion
                unclaimed = models.Q(expansion_uri__isnull=True) | models.Q(expansion_uri='')
                if replaces_default:
                    unclaimed |= models.Q(expansion_uri=replaces_default)
                Collection.objects.filter(unclaimed, id=expansion.collection_version_id).update(
                    expansion_uri=expansion.uri)
                expansion.collection_version.refresh_from_db(fields=['expansion_uri'])

            # force_reevaluate only when set: the task's args stay as older code queues and reads them
            args = (expansion.id, index, True) if force_reevaluate else (expansion.id, index)
            if not builds_now:
                # its args name the expansion, so has_build_to_run tells it from others' builds. A synchronous build
                # has none, which would stay PENDING
                task = Task.new(
                    queue='indexing', username=expansion.created_by, name=seed_children_to_expansion.__name__,
                    args=list(args))

                def queue_build():
                    seed_children_to_expansion.apply_async(
                        args, queue=task.queue, task_id=task.id, persist_args=True)
                    expansion.record_build_queued()  # only once it's published
                if queues_in_transaction:
                    # never committed without its build, which waits for the commit (no worker on older code does)
                    expansion.hold_until_committed()
                    queue_build()
                else:
                    transaction.on_commit(queue_build)
        if builds_now:
            seed_children_to_expansion(*args)  # as it's queued

        return expansion

    def supplement_bases(self):
        """The code system versions supplements may apply to in it: those it recorded using (explicit and evaluated),
        and each that selected a member (ConceptMembership, which under FHIR's rules a value set it imports passes on),
        but supplements, by id"""
        from core.sources.models import Source
        ids = {*self.explicit_source_versions.values_list('id', flat=True),
               *self.evaluated_source_versions.values_list('id', flat=True),
               *ConceptMembership.objects.filter(expansion_id=self.id).values_list('source_version_id', flat=True)}
        return list(Source.objects.filter(id__in=ids).exclude(content_type=CONTENT_TYPE_SUPPLEMENT).order_by('id'))

    def record_supplements(self, evaluation):
        """
        Under FHIR's rules, the supplements the evaluation applies to each code system version it used
        (supplement_bases), in supplements_used (core.sources.supplements.SupplementUse.entry). One named or declared
        that applies to none of them is left out; what answers a request asks ExpansionEvaluation.require_applied. When
        no supplement may apply (ExpansionEvaluation.asks_supplements), or under OCL's own rules, it records none, and
        only a record left by an earlier build is written over.
        """
        used = [use.entry(base) for base in self.supplement_bases()
                for use in evaluation.supplements_for(base, self.collection_version)] if evaluation.asks_supplements(
                    self.collection_version) and evaluation.fhir_rules else []
        if used != (self.supplements_used or []):
            self.supplements_used = used
            self.save(update_fields=['supplements_used', 'updated_at'])

    def set_built_as_release(self):
        """A version's, not HEAD's, made under the lock toggle is built as a release's (latest): evaluated under locks
        and with HEAD rows swapped whatever the toggle is later, so a rebuild gives what its build did"""
        if not self.built_with and not self.collection_version.is_head and \
                CollectionReference.is_expansion_locked_repo_version_on():
            self.built_with = VERSION_EXPANSION_LATEST

    def take_mnemonic(self, auto_mnemonic=None):
        """Its mnemonic, so its URL, settled under its version's lock: one its version's expansions use, active or not,
        is refused. With auto_mnemonic it's the version's automatic expansion: an existing one is reused if it can be"""
        version = self.collection_version
        version.lock_for_new_expansion()
        expansions = Expansion.objects.filter(collection_version_id=version.id)
        if auto_mnemonic:
            reusable = version.get_reusable_automatic_expansion()
            if reusable:
                return reusable
            if not expansions.filter(mnemonic=auto_mnemonic).exists():
                self.mnemonic = auto_mnemonic
            # else held by one not to reuse (a request named so before the name was the seed's, or a build maybe
            # never queued), so this one is named by its id
        if self.mnemonic and expansions.filter(mnemonic=self.mnemonic).exists():
            raise ValidationError({'mnemonic': [EXPANSION_MNEMONIC_TAKEN.format(self.mnemonic)]})
        return None

    @property
    def is_reusable_as_automatic(self):
        """Its version's automatic expansion (is_auto_generated), active; still building only if that build is recorded
        as queued (record_build_queued), else it may never have been"""
        return self.is_active and self.is_auto_generated and not self.is_build_abandoned

    @property
    def is_build_abandoned(self):
        """Still processing with no build recorded as queued (record_build_queued): its build may never have been"""
        return self.is_processing and not self.build_queued_at

    def queue_rebuild(self, keep_locks=False, user=None):
        """
        Marks it processing and queues its rebuild from scratch, as the API's re-evaluate route does
        (seed_children_to_expansion with force_reevaluate; keep_locks, keeping the versions it evaluated). The build is
        sent once the caller's transaction commits, so it reads what that transaction wrote. Its refusal, as text, while
        it's already being built or its version is exporting it, and nothing is queued; else None. Its task is the
        user's who asked for it, as the route's is, else its creator's. One that can't be sent is recorded as failed.
        """
        refusal = self.mark_for_rebuild()
        if refusal:
            return refusal
        args = (self.id, True, True, True) if keep_locks else (self.id, True, True)
        if get(settings, 'TEST_MODE', False):
            try:  # run here, as it's queued: its failure recorded (record_build_failed) and not raised, as on a worker
                seed_children_to_expansion(*args)
            except Exception:  # pylint: disable=broad-except
                logger.exception('The rebuild of expansion %s failed', self.id)
            return None
        # its args name the expansion, so has_build_to_run finds it
        task = Task.new(queue='indexing', user=user or self.created_by, name=seed_children_to_expansion.__name__,
                        args=list(args))

        def queue_build():
            try:
                seed_children_to_expansion.apply_async(args, queue=task.queue, task_id=task.id, persist_args=True)
            except Exception:
                # never published: its members are as before the change it was asked for, so it's recorded as a failed
                # build ($expand and export refuse it until it's re-evaluated), which also takes the mark off
                task.delete()
                self.record_build_failed(is_processing=True)
                raise
            self.record_build_queued()  # only once it's published
        transaction.on_commit(queue_build)
        return None

    def mark_for_rebuild(self):
        """Marks it processing, for a rebuild its caller then sends (queue_rebuild, the re-evaluate route). Its refusal,
        as text, while it's already being built or its version is exporting it, and it isn't marked; else None."""
        expansions = Expansion.objects.filter(id=self.id)
        # marked in one update, so of two callers only one goes on, and only it can take the mark off
        if self.is_processing or not expansions.filter(is_processing=False).update(
                is_processing=True, build_queued_at=None, updated_at=timezone.now()):
            return EXPANSION_IS_PROCESSING
        # an export being written would list members from before and after, and be uploaded after the clean-up. Marked
        # first, and the version read after: an export marks itself before it waits for the expansion, so one of the
        # two sees the other
        try:
            version = Collection.objects.get(id=self.collection_version_id)
            exporting = version.expansion_uri == self.uri and version.is_exporting
        except Exception:
            expansions.update(is_processing=False)
            raise
        if exporting:
            expansions.update(is_processing=False)
            return VERSION_IS_EXPORTING
        self.is_processing = True
        return None

    def record_build_queued(self):
        """Its build is queued: read by is_reusable_as_automatic. Not once it's ended, so a fast build leaves none"""
        self.build_queued_at = timezone.now()
        Expansion.objects.filter(id=self.id, is_processing=True).update(build_queued_at=self.build_queued_at)

    def clear_build_queued(self):
        self.build_queued_at = None
        Expansion.objects.filter(id=self.id, build_queued_at__isnull=False).update(build_queued_at=None)

    @staticmethod
    def is_build_queued_in_transaction():
        return bool(Toggle.get(EXPANSION_BUILD_QUEUED_IN_TRANSACTION_TOGGLE))

    def get_id_mnemonic(self):
        """An unnamed one's mnemonic, under its version's lock: its id, with a suffix if another of its version's
        expansions was named that"""
        taken = set(Expansion.objects.filter(collection_version_id=self.collection_version_id).exclude(
            id=self.id).values_list('mnemonic', flat=True))
        mnemonic, suffix = str(self.id), 0
        while mnemonic in taken:
            suffix += 1
            mnemonic = f'{self.id}-{suffix}'
        return mnemonic

    def hold_until_committed(self):
        """Until this transaction ends, its build, queued inside it, waits to read it (wait_until_committed)"""
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', [f'Expansion.persist.{self.id}'])

    @staticmethod
    def wait_until_committed(expansion_id):
        """Until the transaction that made it and queued its build (hold_until_committed) has ended"""
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                'SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))', [f'Expansion.persist.{expansion_id}'])

    @classmethod
    def build_at_request_time(  # pylint: disable=too-many-arguments
            cls, collection_version, evaluation, parameters=None, locks_of=None, falls_back=None):
        """A new expansion of the collection version, built now under the evaluation, which must be open at request
        time (ExpansionEvaluation.at_request_time): unindexed, with no write-back, health marks or tasks, in what the
        evaluation's caller can view, and gone once the evaluation closes. Refused for a version the evaluation may
        not build (ExpansionEvaluation.can_build), which its caller should have answered as not found. `locks_of`: an
        expansion whose locks it starts from, as its own (what it chose for references naming no version, and how it
        was built). `falls_back`: its system_versions_that_fall_back, when its parameters aren't all that expansion's"""
        if not evaluation.is_request_time:
            raise ValueError('An expansion is built at request time only under an evaluation open at request time')
        if not evaluation.can_build(collection_version):
            raise PermissionDenied()
        expansion = cls(
            collection_version=collection_version, parameters=parameters or {}, mnemonic=generate_temp_version(),
            created_by=collection_version.updated_by, updated_by=collection_version.updated_by, is_automatic=False,
            built_with=locks_of.built_with if locks_of else None,
            # which of its system-version entries fall back (system_versions_that_fall_back)
            unresolved_repo_versions=locks_of.unresolved_by_parameters if locks_of else [])
        expansion._falls_back = falls_back
        expansion.clean()
        expansion.save()
        if locks_of:
            expansion.evaluated_source_versions.set(locks_of.evaluated_source_versions.all())
            expansion.evaluated_collection_versions.set(locks_of.evaluated_collection_versions.all())
        # so an import of the version reads it as it is when its importer is evaluated under the same parameters,
        # narrowed to the same codes (ExpansionEvaluation.narrowed_to)
        evaluation.built[expansion.id] = (json.dumps(ExpansionParameters.version_parameters(
                expansion.parameters), sort_keys=True),
                                          evaluation.narrowing)
        evaluation.own_expansion_ids.add(expansion.id)
        expansion.seed_children(index=False, evaluation=evaluation)
        return expansion

    def get_mappings_for_concept(self, concept, include_indirect=False):
        concept_criteria = [concept.uri, drop_version(concept.uri)]
        criteria = models.Q(from_concept__uri__in=concept_criteria)
        if include_indirect:
            criteria |= models.Q(to_concept__uri__in=concept_criteria)
        return self.mappings.filter(criteria)

    @staticmethod
    def get_should_link_repo_versions_criteria():
        return models.Q(
            explicit_source_versions__isnull=True, explicit_collection_versions__isnull=True,
        ) & models.Q(models.Q(concepts__isnull=False) | models.Q(mappings__isnull=False))

    def link_repo_versions(self):
        from core.sources.models import Source
        concept_source_ids = set(self.concepts.values_list('parent_id', flat=True))
        mapping_source_ids = set(self.mappings.values_list('parent_id', flat=True))
        sources = Source.objects.filter(id__in=[*concept_source_ids, *mapping_source_ids])
        for source in sources:
            version = source.get_latest_released_version() or source.get_latest_version() or source
            if version:
                self.explicit_source_versions.add(version)

    @cached_property
    def recorded_explicit_source_versions(self):
        return list(self.explicit_source_versions.all())

    @cached_property
    def recorded_evaluated_source_versions(self):
        return list(self.evaluated_source_versions.all())

    def get_parameters_for(self, access):
        """Its parameters as a reader (ValueSetViewAccess) may see them: an entry of a parameter that names repo
        versions is kept only if it's verified as theirs to see. The stored ones are unchanged"""
        parameters = self.parameters
        if access.is_staff or not isinstance(parameters, dict):
            return parameters
        shown, resolution = dict(parameters), {}
        for key, value in parameters.items():
            klasses = self.get_parameter_repo_classes(key)
            if not klasses or not value:
                continue
            if not isinstance(value, str):
                if not access.is_insider(self.collection_version):
                    shown.pop(key)
                continue
            if not resolution:  # read only when an entry is judged, so a page of the defaults reads nothing more
                resolution.update(
                    namespace=self.get_system_version_namespace(self.collection_version.parent_url),
                    evaluation=ExpansionEvaluation())
            entries = ExpansionParameters.entries_of(value)
            kept = [entry for entry in entries if self.is_parameter_entry_visible(
                entry, klasses, access, resolution['namespace'], resolution['evaluation'])]
            if len(kept) < len(entries):
                shown[key] = ','.join(kept)
                if not kept:
                    shown.pop(key)
        return shown

    @staticmethod
    def get_parameter_repo_classes(key):
        """The repository classes a parameter's entries name: none for one that names no repo versions"""
        from core.sources.models import Source
        name = key.replace(' ', '') if isinstance(key, str) else key
        if name in (SYSTEM_VERSION, FORCE_SYSTEM_VERSION, CHECK_SYSTEM_VERSION, WILDCARD_SYSTEM_VERSION):
            return (Source,)
        if name == DEFAULT_VALUESET_VERSION:
            return (Collection,)
        if name == ExpansionParameters.EXCLUDE_SYSTEM:
            return Source, Collection
        return ()

    def is_parameter_entry_visible(  # pylint: disable=too-many-arguments
            self, entry, klasses, access, namespace, evaluation, naming_nothing=None):
        """Whether a reader may see a parameter entry, in any form (url|version, a version in an OCL path, a canonical
        URL): a live version if they can view it, a deleted locked one if they may know it. Anything else only shows
        to the collection's owner and its organization's members, unless `naming_nothing` says otherwise"""
        try:
            for klass in klasses:
                url, version = ExpansionEvaluation.split_version(entry)
                found, _ = evaluation.resolve(klass, url, namespace, version)
                if found.id:  # a source's resolver can answer a collection URL too
                    found_class = type(found)
                    criteria = found_class.get_viewable_versions_criteria(access.user)
                    return criteria is None or found_class.objects.filter(criteria, id=found.id).exists()
                record = self.get_deleted_lock_record(klass, url, version, namespace, evaluation)
                if record:
                    return may_know_deleted_version(record.get('url'), record.get('public'), access)
        except ValueError:
            pass  # malformed, so the resolver can't read it: not verified
        return access.is_insider(self.collection_version) if naming_nothing is None else naming_nothing

    def get_deleted_lock_record(self, klass, url, version, namespace, evaluation):  # pylint: disable=too-many-arguments
        """The record of the deleted locked version an entry names (deleted_locked_repo_versions), its repository read
        from a canonical URL or an OCL path, with the version given apart or in the path. None if it names none"""
        repo_url = None
        if is_canonical_uri(url):
            repository, _ = evaluation.resolve(klass, url, namespace)
            repo_url = drop_version(repository.uri) if repository.id else None
        else:
            path = url if url.endswith('/') else url + '/'
            if version is None and is_versioned_uri(path):
                version = path.split('/')[-2]
            repo_url = drop_version(path)
        version = decode_string(version) if version else version
        return next((
            record for record in self.deleted_locked_repo_versions or []
            if repo_url and record.get('repo_url') == repo_url and record.get('version') == version), None)

    def get_viewable_source_versions(self, relation, user):
        """A recorded source version list without the versions `user` can't view (has_view_access): it may name the
        owner's private ones, which its builds view"""
        from core.sources.models import Source
        criteria = Source.get_viewable_versions_criteria(user)
        versions = getattr(self, relation).all()
        return versions if criteria is None else versions.filter(criteria)

    @property
    def recorded_source_versions(self):
        return [*self.recorded_explicit_source_versions, *self.recorded_evaluated_source_versions]

    @cached_property
    def recorded_evaluated_collection_versions(self):
        return list(self.evaluated_collection_versions.all())

    @cached_property
    def recorded_explicit_collection_versions(self):
        return list(self.explicit_collection_versions.all())

    def get_recorded_named_collection_version(self, valueset):
        """The explicit collection version this expansion recorded for a value set named with its version, if any"""
        if not CollectionReference.is_explicit_valueset(valueset):
            return None
        url, version = split_canonical(valueset)
        if version:
            return next((
                recorded for recorded in self.recorded_explicit_collection_versions
                if recorded.version == version and url in (recorded.canonical_url, drop_version(recorded.uri))), None)
        path = url if url.endswith('/') else url + '/'
        return next((recorded for recorded in self.recorded_explicit_collection_versions if recorded.uri == path), None)

    @staticmethod
    def get_versions_of_repo(versions, repo_version):
        repo_uri = drop_version(repo_version.uri)
        return [version for version in versions if drop_version(version.uri) == repo_uri]

    @cached_property
    def version_rules(self):
        """The version parameters a build given no evaluation applies under FHIR's rules, None when it applies none
        (core.collections.version_rules): what decides a reference's version, asked outside a build"""
        return VersionRules.of(
            self, ExpansionEvaluation(), system_version_differs=True, falls_back=self.system_versions_that_fall_back)

    @cached_property
    def wildcard_pins(self):
        """get_pinned_wildcard_versions, asked outside a build"""
        return self.get_pinned_wildcard_versions(
            ExpansionEvaluation(), self.get_system_version_namespace(self.collection_version.parent_url))

    @cached_property
    def value_set_version_rules(self):
        """The versions default-valueset-version gives value sets, which a build applies under either rules
        (VersionRules.value_set_versions_of): asked outside a build, as a build reads them"""
        rules = self.version_rules
        return rules.value_set_versions if rules else VersionRules.value_set_versions_of(self, ExpansionEvaluation())

    @cached_property
    def built_version_rules(self):
        """version_rules as its builds applied them, whatever the switch says now: FHIR's or OCL's own, as
        built_under_fhir_rules records. Not known, FHIR's for one that keeps them (versions_apart), else as the switch
        says"""
        if self.built_under_fhir_rules is None:
            fhir_rules = True if self.versions_apart is not None else None
        else:
            fhir_rules = self.built_under_fhir_rules
        return VersionRules.of(
            self, ExpansionEvaluation(fhir_rules=fhir_rules),
            system_version_differs=True, falls_back=self.system_versions_that_fall_back)

    def get_source_versions_given(self, reference):
        """The source version FHIR's rules gave a reference when this was built, as recorded: by a version parameter ([]
        when it named none that existed), or by the wildcard it names ([] when the build recorded it as naming none, as
        one without the rules does). None when nothing recorded says: neither applies, or the version is gone"""
        if reference.names_wildcard_version and self.is_unresolved_system(reference):
            return []  # what the build recorded, whatever the switch or a parameter says now
        rules = self.built_version_rules
        rule = rules.rule_for(reference) if rules else None
        if rule:
            if reference.to_unresolved_system(rule.entry) in (self.unresolved_repo_versions or []):
                return []
            key = rule.version.repository_key if rule.version else reference.system_repository
            recorded = [
                version for version in self.recorded_evaluated_source_versions
                if version.repository_key == key and version_matches(rule.spec, version.version)]
            if recorded:
                return recorded
        if not reference.names_wildcard_version:
            return None
        picked = reference.get_kept_wildcard_version(self.recorded_explicit_source_versions)
        return [picked] if picked else None

    def is_unresolved_system(self, reference):
        """Whether the build recorded the reference's code system version as naming none, as a build without FHIR's
        rules records a wildcard"""
        return reference.to_unresolved_system() in (self.unresolved_repo_versions or [])

    def get_source_versions_resolved_by(self, reference, repo_version):
        """The source versions of repo_version's repository this expansion recorded for the reference"""
        explicit = self.get_versions_of_repo(self.recorded_explicit_source_versions, repo_version)
        if reference.is_versionless_expression:
            return self.get_versions_of_repo(self.recorded_evaluated_source_versions, repo_version) or explicit
        if reference.can_resolve_to_repo_version_with_resource_version:
            recorded_ids = {version.id for version in explicit}
            holders = [
                version for version in reference.get_repo_versions_with_resource_version(repo_version)
                if version.id in recorded_ids
            ]
            locked = self.get_versions_of_repo(self.recorded_evaluated_source_versions, repo_version)
            return compact([CollectionReference.pick_repo_version_with_resource_version(holders, locked)]) or explicit
        return [repo_version]

    def get_collection_versions_resolved_by(self, valueset, repo_version):
        """The value set versions of repo_version's repository this expansion recorded for a reference's value set;
        a value set named without a version evaluates into evaluated_collection_versions only, never explicit"""
        if CollectionReference.is_explicit_valueset(valueset):
            return [repo_version]
        return self.get_versions_of_repo(self.recorded_evaluated_collection_versions, repo_version)

    def get_unresolved_repo_versions_for(self, user):
        """The unresolved entries as `user` may read them: why a value set couldn't be applied only when they can
        view each version of it this expansion recorded that the entry may name, else it answers as one not found. Ids
        OCL records for its own checks (UNRESOLVED_ENTRY_IDS) are left out, and the version parameter's entry that left
        one unresolved unless they may see it in the parameters (is_parameter_entry_visible)"""
        entries = []
        recorded = None
        resolution = {}
        for entry in self.unresolved_repo_versions or []:
            if entry.get('parameter') and not self.is_unresolved_parameter_visible(entry, user, resolution):
                entry = {key: value for key, value in entry.items() if key != 'parameter'}
            if entry.get('via'):  # met evaluating value sets again: what it is only to a reader who can view them all
                ids = set(entry.get('via_versions') or [])
                route = list(Collection.objects.filter(id__in=ids))
                if not ids or len(route) != len(ids) or not all(_version.has_view_access(user) for _version in route):
                    entry = {'type': entry.get('type'), 'via': entry['via']}
            elif entry.get('reason') and entry.get('type') == 'reference.valueset':
                if recorded is None:
                    recorded = self.get_recorded_collection_versions()
                versions = self.get_recorded_valueset_versions(entry, recorded)
                if not versions or not all(_version.has_view_access(user) for _version in versions):
                    entry = {key: value for key, value in entry.items() if key != 'reason'}
            entries.append({key: value for key, value in entry.items() if key not in UNRESOLVED_ENTRY_IDS})
        return entries

    def is_unresolved_parameter_visible(self, entry, user, resolution):
        """Whether `user` may see the version parameter's entry an unresolved entry names: hidden if it names a version
        they can't view, or a deleted one they may not know. `resolution` holds what's read for the first, for the
        rest"""
        from core.collections.health import ValueSetViewAccess
        if not resolution:
            resolution.update(
                access=ValueSetViewAccess(user), evaluation=ExpansionEvaluation(),
                namespace=self.get_system_version_namespace(self.collection_version.parent_url))
        access = resolution['access']
        if access.is_staff:
            return True
        klasses = self.get_parameter_repo_classes(
            DEFAULT_VALUESET_VERSION if entry.get('type') == 'reference.valueset' else SYSTEM_VERSION)
        return self.is_parameter_entry_visible(
            entry['parameter'], klasses, access, resolution['namespace'], resolution['evaluation'], naming_nothing=True)

    def get_recorded_collection_versions(self):
        return [*self.explicit_collection_versions.all(), *self.evaluated_collection_versions.all()]

    def get_recorded_valueset_versions(self, entry, recorded=None):
        """
        The value set versions this expansion recorded that an unresolved entry's URL may name: the one it resolves to
        now when it names a version, else each version of that value set; and, as a canonical URL may since have come
        to name another value set, each with that canonical URL too, its own or its value set's (and the version, when
        it names one). [] when it names none of the first: then what failed can't be told. `recorded`:
        get_recorded_collection_versions, when already read.
        """
        url = entry.get('url') or ''
        version, _ = Collection.resolve_reference_expression(url, entry.get('namespace'))
        if not version.id:
            return []
        recorded = self.get_recorded_collection_versions() if recorded is None else recorded
        named = CollectionReference.is_explicit_valueset(url)
        resolved = [_version for _version in recorded if _version.id == version.id or (
            not named and drop_version(_version.uri) == drop_version(version.uri))]
        if not resolved or not is_canonical_uri(url):
            return resolved
        canonical, canonical_version = split_canonical(url)
        heads = set(Collection.objects.filter(version=HEAD, canonical_url=canonical).values_list('uri', flat=True))
        return [_version for _version in recorded if _version in resolved or (
            (_version.canonical_url == canonical or drop_version(_version.uri) in heads) and
            canonical_version in (None, _version.version))]

    @staticmethod
    def get_valueset_entry_versions(url, namespace, recorded):
        """The value set versions an unresolved entry names: those the build recorded, if any, not the one the URL
        resolves to now. None found: []"""
        version, _ = Collection.resolve_reference_expression(url, namespace)
        if not version.id:
            return []
        return [
            _version for _version in recorded if drop_version(_version.uri) == drop_version(version.uri)] or [version]

    def is_valueset_unresolved_by_a_parameter(self, valueset, namespace):
        """Whether default-valueset-version named no version of it that existed when this was built"""
        return any(
            entry.get('type') == 'reference.valueset' and entry.get('parameter') and entry.get('url') == valueset and
            entry.get('namespace') == namespace for entry in self.unresolved_repo_versions or [])

    def mark_resource_versions_without_repository(self, save=False):
        """Entries a build stored before it marked them: each resource-version entry whose own reference the build also
        recorded a direct miss of its source for is marked, as a build marks it. Reads only what the build stored; with
        `save`, keeps the marks, re-reading the stored entries under a lock so a concurrent change isn't lost"""
        if save:
            with transaction.atomic():
                stored = Expansion.objects.select_for_update().filter(id=self.id).values_list(
                    'unresolved_repo_versions', flat=True).first() or []
                marked = self.with_resource_versions_without_repository_marked(stored)
                if marked != stored:
                    Expansion.objects.filter(id=self.id).update(unresolved_repo_versions=marked)
        else:
            marked = self.with_resource_versions_without_repository_marked(self.unresolved_repo_versions or [])
        self.unresolved_repo_versions = marked

    def with_resource_versions_without_repository_marked(self, entries):
        def key_of(entry):
            return entry.get('url'), entry.get('namespace') or None

        unmarked = {
            key_of(entry) for entry in entries if entry.get('type') == UNRESOLVED_RESOURCE_VERSION_TYPE and
            not entry.get(UNRESOLVED_REPOSITORY_NOT_FOUND_MARK)}
        # the misses a reference's own lookup records: not a version parameter's, nor one met through a value set
        direct = {
            (entry.get('url'), entry.get('namespace') or None, entry.get('version') or None) for entry in entries
            if entry.get('type') == 'reference.system' and not entry.get('parameter') and not entry.get('via')}
        if not unmarked or not direct:
            return entries
        owner = self.collection_version.parent_url
        missing = set()
        for reference in self.collection_version.references.filter(expression__in={url for url, _ in unmarked}):
            key = (reference.expression, reference.namespace or None)
            # one with no namespace of its own was built in its owner's, or in none with the URL registries off then
            namespaces = [reference.namespace] if reference.namespace else [None, owner]
            if key in unmarked and reference.system and reference.is_resource_versioned and any(
                    (reference.system, namespace, reference.version or None) in direct for namespace in namespaces):
                missing.add(key)
        return [
            {**entry, UNRESOLVED_REPOSITORY_NOT_FOUND_MARK: True}
            if entry.get('type') == UNRESOLVED_RESOURCE_VERSION_TYPE and key_of(entry) in missing else entry
            for entry in entries]

    def is_unresolved_resource_version(self, reference):
        entry = reference.to_unresolved_resource_version()
        return reference.is_resource_versioned and any(
            {key: value for key, value in recorded.items() if key != UNRESOLVED_REPOSITORY_NOT_FOUND_MARK} == entry
            for recorded in self.unresolved_repo_versions or [])

    def get_resolved_repo_version_diff_with_latest_updates(self, access=None):
        """Each recorded repo version a rebuild would move, with what its repository resolves to now. With a reader's
        ValueSetViewAccess, only when they can view both versions"""
        diff = {}
        evaluation = ExpansionEvaluation()  # what a rebuild given no evaluation follows
        kept_ids = self.get_repo_version_ids_a_rebuild_keeps(evaluation)

        def update_diffs(rel):
            for version in get(self, rel).filter():
                if version.url in diff or version.id in kept_ids[rel]:
                    continue
                repo_url = drop_version(version.url)
                resolved, _ = evaluation.resolve(ConceptContainerModel, repo_url)
                # a repository that no longer resolves is answered as an unsaved one, with no URL
                if resolved and resolved.id and resolved.url != version.url:
                    if access and not (access.can_view_repo_version(version) and
                                       access.can_view_repo_version(resolved)):
                        continue
                    diff[version.url] = resolved.url

        for relation in self.REPO_VERSION_RELATIONS:
            update_diffs(relation)

        return diff

    def get_repo_version_ids_a_rebuild_keeps(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
            self, evaluation=None):
        """By relation, the recorded versions a rebuild records again: those references or system-version name, the
        release a concept or mapping version picks, and a lock-built expansion's value set locks. Resolved as a rebuild
        under `evaluation` resolves them (by default, one given none): under FHIR's rules, wildcards and a declared
        version algorithm, with the versions the version parameters decide, and the versions a lock-built
        expansion's wildcard references keep"""
        from core.sources.models import Source
        evaluation = evaluation or ExpansionEvaluation()
        default_namespace = self.get_system_version_namespace(self.collection_version.parent_url)
        system_versions = [
            version for _, version in self.resolve_system_version_entries(
                ExpansionParameters.get_system_version(self.parameters), default_namespace, evaluation) if version.id
        ]
        kept = {
            'explicit_source_versions': set(),
            'explicit_collection_versions': set(),
            'evaluated_source_versions': {version.id for version in system_versions},
            'evaluated_collection_versions': set(
                self.evaluated_collection_versions.filter(is_active=True).values_list('id', flat=True)
            ) if self.built_with == VERSION_EXPANSION_LOCK else set(),
        }
        # under the rules, the version parameters decide each reference's version (rule_for), and give value sets
        # named without one theirs
        version_rules = VersionRules.of(self, evaluation, system_version_differs=True)
        if version_rules:
            kept['evaluated_source_versions'] = set()
        # as a build reads them (add_references): default-valueset-version under either rules, and the versions
        # wildcard-system-version keeps under FHIR's
        value_set_versions = version_rules.value_set_versions if version_rules else \
            VersionRules.value_set_versions_of(self, evaluation)
        kept['evaluated_collection_versions'].update(
            rule.version.id for rule in (value_set_versions or {}).values() if rule.version)
        pinned_wildcards = self.get_pinned_wildcard_versions(evaluation, default_namespace)
        wildcard_picks = None  # a lock-built expansion's, read when a wildcard reference needs them
        resolved = {}

        def resolve(klass, url, namespace, version=None):
            key = (klass, url, namespace, version)
            if key not in resolved:
                repo_version = evaluation.resolve(klass, url, namespace, version)[0]
                resolved[key] = repo_version if repo_version.id else None
            return resolved[key]

        # evaluated_versions as (version, include, id): a build takes its includes first, then its exclusions in the
        # order they were added, so an exclusion picks only among those before it
        evaluated_versions, resource_versioned = [], {}
        references = self.collection_version.references.filter(
            models.Q(system__isnull=False) | models.Q(valueset__isnull=False))
        no_resource_version = models.Q(resource_version__isnull=True) | models.Q(resource_version='')
        resolution_on = CollectionReference.is_resource_version_repo_resolution_on()
        # each distinct way of naming repositories once, with its first reference. Concept or mapping version references
        # are loaded only for the release pick; without it they keep what their system or value sets name, as any does
        named = (references.filter(no_resource_version) if resolution_on else references).values_list(
            'system', 'version', 'namespace', 'valueset', 'include').annotate(first_id=Min('id')).order_by()
        resource_version_references = references.exclude(no_resource_version).only(
            'system', 'version', 'namespace', 'valueset', 'code', 'resource_version', 'reference_type', 'expression',
            'include'
        ) if resolution_on else []
        for reference, reference_id in [
                *((CollectionReference(
                    system=system, version=version, namespace=namespace, valueset=valueset, include=include
                ), first_id) for system, version, namespace, valueset, include, first_id in named),
                *((reference, reference.id) for reference in resource_version_references)]:
            namespace = reference.namespace or default_namespace
            for valueset in reference.valueset or []:
                version = resolve(Collection, valueset, namespace) \
                    if valueset and CollectionReference.is_explicit_valueset(valueset) else None
                if version:  # explicit or evaluated, as the toggle classified it, a named version stays
                    kept['explicit_collection_versions'].add(version.id)
                    kept['evaluated_collection_versions'].add(version.id)
            if not reference.system:
                continue
            if reference.can_resolve_to_repo_version_with_resource_version:
                latest = resolve(Source, reference.system, namespace)
                if latest:
                    resource_versioned.setdefault(latest.id, (latest, []))[1].append(reference)
                continue
            if version_rules or (reference.names_wildcard_version and evaluation.fhir_rules):
                reference.set_evaluation(evaluation)  # read as a rebuild reads it, in its namespace
                reference.__dict__['resolution_namespace'] = namespace
            rule = version_rules.rule_for(reference) if version_rules else None
            if rule:  # a parameter decides its version, recorded as evaluated
                if rule.version:
                    kept['evaluated_source_versions'].add(rule.version.id)
                    evaluated_versions.append((rule.version, reference.include, reference_id))
                continue
            version = resolve(Source, reference.system, namespace, reference.version or None)
            pinned = pinned_wildcards.get(reference.system_repository) if reference.names_wildcard_version and \
                evaluation.fhir_rules else None
            if pinned:  # the version it keeps, else none: never a newer one
                version = reference.get_kept_wildcard_version(pinned[1])
            elif self.built_with == VERSION_EXPANSION_LOCK and reference.names_wildcard_version and \
                    evaluation.fhir_rules:
                if wildcard_picks is None:
                    wildcard_picks = list(self.explicit_source_versions.filter(is_active=True))
                version = reference.get_kept_wildcard_version(wildcard_picks) or version
            if not version:
                continue
            if not reference.is_versionless_expression:
                kept['explicit_source_versions'].add(version.id)
                continue
            # as a build evaluates it: in what system-version names for its source, else in the version it resolves to.
            # A reference to a concept or mapping version picks among these
            picked_from = [
                entry for entry in system_versions if drop_version(entry.uri) == drop_version(version.uri)
            ] or [version]
            evaluated_versions.extend((_version, reference.include, reference_id) for _version in picked_from)
        if resolution_on:
            for latest, references in resource_versioned.values():
                holders = CollectionReference.get_repo_versions_holding_resource_versions(references, latest)
                for reference in references:
                    picked = CollectionReference.pick_repo_version_with_resource_version(
                        holders.get(reference.resource_version_key, []), [
                            _version for _version, include, evaluated_id in evaluated_versions
                            if include or (not reference.include and evaluated_id < reference.id)])
                    if picked:
                        kept['explicit_source_versions'].add(picked.id)
        return kept

    def dry_run_rebuild(self):
        """What a rebuild would change. Rolled back, so nothing is saved or indexed"""
        before = self.get_rebuild_snapshot()
        with transaction.atomic():
            started_at = time.time()
            self.seed_children(index=False, force_reevaluate=True)
            seconds = round(time.time() - started_at, 2)
            after = self.get_rebuild_snapshot()
            transaction.set_rollback(True)
        self.refresh_from_db()
        return {'expansion': self.uri, 'seconds': seconds, **self.diff_rebuild_snapshots(before, after)}

    def get_rebuild_snapshot(self):
        """Its members, one per concept (the newest version of it), the versions it recorded and what it couldn't
        resolve; and, when it keeps two versions of one source apart, each concept's (source version, concept version)
        memberships"""
        snapshot = {
            'concepts': dict(self.concepts.order_by('id').values_list('versioned_object_id', 'uri')),
            'mappings': dict(self.mappings.values_list('versioned_object_id', 'uri')),
            **{
                relation: sorted(get(self, relation).values_list('uri', flat=True))
                for relation in self.REPO_VERSION_RELATIONS
            },
            'unresolved_repo_versions': list(self.unresolved_repo_versions or []),
        }
        if self.versions_apart:
            versions = {}
            for versioned_object_id, version_uri, uri in ConceptMembership.objects.filter(
                    expansion_id=self.id).values_list('concept__versioned_object_id', 'source_version__uri',
                                                      'concept__uri'):
                versions.setdefault(versioned_object_id, []).append([version_uri, uri])
            snapshot['concept_versions'] = {key: sorted(entries) for key, entries in versions.items()}
        return snapshot

    def diff_rebuild_snapshots(self, before, after):
        diff = {'references': {}, 'unattributed': []}
        apart = 'concept_versions' in before or 'concept_versions' in after
        for resource_type in ('concepts', 'mappings', *(['concept_versions'] if apart else [])):
            changes = self.diff_members(before.get(resource_type, {}), after.get(resource_type, {}))
            references = self.get_references_by_versioned_object(resource_type, list(changes))
            for versioned_object_id, change in changes.items():
                change = {'type': resource_type, **change}
                expressions = references.get(versioned_object_id)
                if not expressions:
                    diff['unattributed'].append(change)
                for expression in expressions or []:
                    diff['references'].setdefault(expression, []).append(change)
            diff[resource_type] = {
                status: len([change for change in changes.values() if change['status'] == status])
                for status in ('added', 'removed', 'changed')
            }
        for field in [*self.REPO_VERSION_RELATIONS, 'unresolved_repo_versions']:
            if before[field] != after[field]:
                diff[field] = {'before': before[field], 'after': after[field]}
        return diff

    @staticmethod
    def diff_members(before, after):
        changes = {}
        for versioned_object_id in before.keys() | after.keys():
            old, new = before.get(versioned_object_id), after.get(versioned_object_id)
            if old != new:
                status = 'added' if not old else 'removed' if not new else 'changed'
                changes[versioned_object_id] = {'status': status, 'before': old, 'after': new}
        return changes

    def get_references_by_versioned_object(self, resource_type, versioned_object_ids):
        """Expressions of this collection version's references whose resolved resources hold each versioned object"""
        resource = 'mapping' if resource_type == 'mappings' else 'concept'
        through = ReferencedConcept if resource == 'concept' else ReferencedMapping
        rows = through.objects.filter(
            reference__collection_id=self.collection_version_id,
            **{f'{resource}__versioned_object_id__in': versioned_object_ids}
        ).values_list(f'{resource}__versioned_object_id', 'reference__expression').distinct()
        references = {}
        for versioned_object_id, expression in rows:
            references.setdefault(versioned_object_id, []).append(expression)
        return references

    def _get_resources_index_collection_fields(self):
        return {
            'expansion': [self.mnemonic],
            'expansion_url': [self.uri],
            'collection_version': [self.collection_version_name],
            'collection': [self.collection_version_mnemonic],
            'collection_url': [self.collection_version_url],
            'collection_owner_url': [self.owner_url],
        }

    def save(self, *args, force_insert=False, force_update=False, using=None, update_fields=None):
        if update_fields is None and not force_insert and not self._state.adding:
            # these are written only by their own updates, so a save from an older copy can't undo them
            update_fields = [
                field.name for field in self._meta.concrete_fields
                if not field.primary_key and field.name not in self.SEPARATELY_WRITTEN_FIELDS]
        super().save(*args, force_insert=force_insert, force_update=force_update, using=using,
                     update_fields=update_fields)

    @staticmethod
    def is_health_on():
        return bool(Toggle.get(EXPANSION_HEALTH_TOGGLE))

    def update_health(self):
        """Computes and saves the health summary of a version's default expansion, the only one health is kept for
        for now. Stored as current only if nothing marked it while it computed. A failure is logged and leaves it
        out of date; it never fails the build that called it"""
        if not self.is_health_on():
            return None
        from core.collections.health import ExpansionHealth
        expansions = Expansion.objects.filter(id=self.id)
        # read now, not from the version a build loaded at its start: the default may have changed since
        if not Collection.objects.filter(id=self.collection_version_id, expansion_uri=self.uri).exists():
            expansions.update(health=None, health_is_current=None)
            self.health = None
            return None
        revision = expansions.values_list('health_revision', flat=True).first()
        if revision is None:
            return None
        try:
            health = ExpansionHealth(self).compute()
        except Exception:  # pylint: disable=broad-except
            logger.exception('Expansion health failed for %s', self.uri)
            # None, not False: nothing is queued, so the next change queues a recompute
            expansions.filter(health_revision=revision).update(health_is_current=None)
            return None
        # the store bumps it too, so an older run that ends after a newer one (a rebuild's) can't overwrite it. Never
        # during a build, which may have cleared the members: the build computes its own once it ends
        is_default = Collection.objects.filter(id=OuterRef('collection_version_id'), expansion_uri=OuterRef('uri'))
        # an Exists, not a join, keeps it a one-table update that re-checks the revision of the latest committed row
        if not expansions.filter(Exists(is_default), health_revision=revision, is_processing=False).update(
                health=health, health_is_current=True, health_revision=F('health_revision') + 1):
            # marked, or stored by a newer run, while it computed: a fresh run reads the change
            if not expansions.filter(is_processing=True).exists():
                self.queue_health_recompute(self.id)
            return None
        self.health = health
        self.health_is_current = True
        return health

    @staticmethod
    def queue_health_recompute(expansion_id):
        """One debounced recompute once the caller's transaction commits. A failure to queue leaves it not current
        with nothing queued (None), so the next change queues one"""
        if get(settings, 'TEST_MODE', False):
            compute_expansion_health(expansion_id)
            return

        def queue_recompute():
            try:
                compute_expansion_health.apply_async(
                    (expansion_id,), queue='default', countdown=EXPANSION_HEALTH_DEBOUNCE_SECONDS)
            except Exception:  # pylint: disable=broad-except
                logger.exception('Could not queue expansion health for %s', expansion_id)
                Expansion.objects.filter(id=expansion_id, health_is_current=False).update(health_is_current=None)

        transaction.on_commit(queue_recompute)

    @staticmethod
    def queue_reference_results_refresh(collection_version_id):
        if get(settings, 'TEST_MODE', False):
            refresh_reference_results(collection_version_id)
            return

        def queue_refresh():
            try:
                refresh_reference_results.apply_async((collection_version_id,), queue='indexing')
            except Exception:  # pylint: disable=broad-except
                logger.exception('Could not queue reference results of collection version %s', collection_version_id)

        transaction.on_commit(queue_refresh)

    @classmethod
    def get_default_of(cls, collection_version_id):
        return cls.objects.filter(
            collection_version_id=collection_version_id, collection_version__expansion_uri=F('uri')
        ).select_related('collection_version').first()

    REFERENCE_RESULTS_ATTEMPTS = 3

    def refresh_reference_results(self):
        """The version's references get what this expansion, its default, evaluates them to under the versions it
        recorded. Its members and records stay as they are"""
        if not CollectionReference.is_expansion_locked_repo_version_on() and not self.built_with:
            return  # references then keep the results they were saved with, whatever the default
        for _ in range(self.REFERENCE_RESULTS_ATTEMPTS):
            revision = Expansion.objects.filter(id=self.id).values_list('health_revision', flat=True).first()
            results, resolved_at = self.evaluate_reference_results()
            with transaction.atomic():
                # locked in the order a switch takes them, so a switch or a build's start waits or is seen here
                version = Collection.objects.select_for_update(no_key=True).filter(
                    id=self.collection_version_id).first()
                current = Expansion.objects.select_for_update(no_key=True).filter(id=self.id).values_list(
                    'uri', 'health_revision', 'is_processing').first()
                if not version or not current or version.expansion_uri != current[0] or current[2]:
                    return  # no longer the default, or being built: the switch or the build writes them
                if current[1] == revision:
                    self.save_reference_results(results, resolved_at)
                    # bumped, so a run that read the old results can't store its health as current
                    Expansion.mark_health_not_current([self.id])
                    break
        else:
            logger.warning('%s kept changing, so its references keep their results', self.uri)
            return
        self.update_health()

    def evaluate_reference_results(self):
        """({field: {reference id: resource ids}}, {reference id: last resolved at}), as an evaluation here writes them
        back. Rolled back, so nothing is saved"""
        version = self.collection_version
        swap_head = bool(self.built_with) and not version.is_head
        references = list(version.references.order_by('id'))
        for reference in references:
            reference._async = swap_head  # pylint: disable=protected-access
        with transaction.atomic():
            self.add_references(references, index=False, force_reevaluate=True)
            if swap_head:
                version.replace_head_resources(self)
            results = {field: self.get_stored_reference_results(field) for field in ('concepts', 'mappings')}
            resolved_at = dict(version.references.values_list('id', 'last_resolved_at'))
            transaction.set_rollback(True)
        self.refresh_from_db()
        return results, resolved_at

    def get_stored_reference_results(self, field):
        results = {}
        for reference_id, resource_id in getattr(CollectionReference, field).through.objects.filter(
                reference__collection_id=self.collection_version_id).values_list('reference_id', f'{field[:-1]}_id'):
            results.setdefault(reference_id, set()).add(resource_id)
        return results

    def save_reference_results(self, results, resolved_at):
        references = CollectionReference.objects.filter(
            collection_id=self.collection_version_id).in_bulk(list(resolved_at))
        for field, evaluated in results.items():
            stored = self.get_stored_reference_results(field)
            for reference_id, reference in references.items():
                if stored.get(reference_id) != evaluated.get(reference_id):
                    getattr(reference, field).set(evaluated.get(reference_id, ()))
        for reference_id, reference in references.items():
            if reference.last_resolved_at != resolved_at[reference_id]:
                CollectionReference.objects.filter(id=reference_id).update(last_resolved_at=resolved_at[reference_id])

    @classmethod
    def mark_health_not_current(cls, expansion_ids):
        """Not current, with nothing queued: the next change, the nightly recheck or the backfill computes them. One
        already out of date (False) keeps its queued run. Marked whatever the toggle, as it costs one update"""
        if expansion_ids:
            cls.objects.filter(id__in=expansion_ids).update(
                health_revision=F('health_revision') + 1, health_is_current=models.Case(
                    models.When(health_is_current=False, then=models.Value(False)), default=models.Value(None),
                    output_field=models.BooleanField(null=True)))

    @classmethod
    def before_repository_delete(cls, repo_version, versions):
        """Marks the expansions that recorded the repository not current and plans the deleted-lock records, while
        the rows still exist. Returns what to run once the delete has succeeded: write the records, and mark the same
        expansions again on commit, whatever their flag, so a recompute that ran meanwhile isn't left current"""
        expansion_ids = cls.mark_health_not_current_for_repository(repo_version)
        deleted_locks = cls.plan_deleted_locks(versions)

        def after_delete():
            cls.record_deleted_locks(deleted_locks)
            transaction.on_commit(lambda: cls.mark_health_not_current(expansion_ids))
        return after_delete

    @classmethod
    def plan_deleted_locks(cls, repo_versions):
        """[(ids of the expansions locked to a version, its record)] for versions about to be deleted. Read before
        the delete, while the locks and the version's HEAD still exist"""
        deleted_at = timezone.now().isoformat()
        plan = []
        for version in repo_versions:
            kind = 'collection' if isinstance(version, Collection) else 'source'
            through = getattr(cls, f'evaluated_{kind}_versions').through
            expansion_ids = list(through.objects.filter(**{f'{kind}_id': version.id}).values_list(
                'expansion_id', flat=True).distinct())
            if kind == 'source':
                expansion_ids += cls.get_kept_wildcard_pick_holders(version, expansion_ids)
            if expansion_ids:
                plan.append((expansion_ids, {
                    'url': version.uri, 'repo_url': drop_version(version.uri), 'version': version.version,
                    'type': version.resource_type, 'deleted_at': deleted_at, 'owner_url': version.parent_url,
                    # health names it only where it was visible, as the version is gone by the time anyone asks
                    'public': version.is_publicly_viewable}))
        return plan

    @classmethod
    def get_kept_wildcard_pick_holders(cls, version, known_ids):
        """Under FHIR's rules, the expansions built with lock that keep a source version as their wildcard references'
        pick (add_references) besides those `known_ids` already name: a lock too. The toggle is read only
        when there are some. An exact reference to it is counted as well"""
        holders = list(cls.explicit_source_versions.through.objects.filter(
            source_id=version.id, expansion__built_with=VERSION_EXPANSION_LOCK).exclude(
            expansion_id__in=known_ids).values_list('expansion_id', flat=True).distinct())
        return holders if holders and ExpansionEvaluation().fhir_rules else []

    @classmethod
    def record_deleted_locks(cls, plan):
        """Writes the planned records once the delete has succeeded, and recomputes each expansion's health, so the
        warning shows now rather than at its next change, which a frozen release never gets"""
        entries = ArrayField(models.JSONField())
        expansion_ids = set()
        for locked_ids, entry in plan:
            cls.objects.filter(id__in=locked_ids).update(deleted_locked_repo_versions=models.Func(
                Coalesce(models.F('deleted_locked_repo_versions'), models.Value([], output_field=entries)),
                models.Value([entry], output_field=entries), function='array_cat', output_field=entries))
            expansion_ids.update(locked_ids)
        for expansion in cls.objects.filter(id__in=expansion_ids):
            expansion.mark_health_out_of_date()

    @classmethod
    def mark_health_not_current_for_repository(cls, repo_version):
        """Expansions that recorded a version of repo_version's repository: their classes read its versions, so a
        release, retire, visibility change or delete leaves them not current. Returns their ids"""
        kind = 'collection' if isinstance(repo_version, Collection) else 'source'
        version_ids = repo_version.versions.values('id')
        expansion_ids = list(cls.objects.filter(
            models.Q(**{f'explicit_{kind}_versions__in': version_ids}) |
            models.Q(**{f'evaluated_{kind}_versions__in': version_ids})
        ).values_list('id', flat=True).distinct())
        cls.mark_health_not_current(expansion_ids)
        return expansion_ids

    @classmethod
    def on_default_expansion_change(cls, collection_version, previous_uri):
        """Only the default keeps health: the one that stops being it drops its stored health, and the new default
        is recomputed now rather than by the nightly recheck"""
        expansions = cls.objects.filter(collection_version_id=collection_version.id)
        if previous_uri and previous_uri != collection_version.expansion_uri:
            # bumped, so a run that started while it was the default can't store its result
            expansions.filter(uri=previous_uri).update(
                health=None, health_is_current=None, health_revision=F('health_revision') + 1)
        default = expansions.filter(uri=collection_version.expansion_uri).only('id', 'is_processing').first() \
            if collection_version.expansion_uri else None
        # out of date, not None: its build computes health once it ends. A build that ended meanwhile is recomputed
        marked = default and default.is_processing and cls.is_health_on() and expansions.filter(
            id=default.id, is_processing=True).update(health_is_current=False, health_revision=F('health_revision') + 1)
        if default and not marked:
            default.mark_health_out_of_date()

    @classmethod
    def mark_health_not_current_for_value_set(cls, collection_version):
        """Expansions whose value-set references were judged against this collection version's expansion. Read from
        the two through tables by collection id, which their index answers, rather than a join of the expansions"""
        expansion_ids = set()
        for relation in ('explicit_collection_versions', 'evaluated_collection_versions'):
            expansion_ids.update(getattr(cls, relation).through.objects.filter(
                collection_id=collection_version.id).values_list('expansion_id', flat=True))
        cls.mark_health_not_current(sorted(expansion_ids))

    @classmethod
    def before_members_delete(cls, resource_type, member_ids):
        """Expansions holding these concepts or mappings, before a hard delete takes the membership rows. Returns what
        to run once the delete has run: mark the same expansions again on commit, so a recompute that ran between the
        mark and the delete isn't left current, and recount the collection versions they're the default of by then"""
        expansion_ids = list(cls.objects.filter(
            **{f'{resource_type}__id__in': member_ids}).values_list('id', flat=True).distinct())
        cls.mark_health_not_current(expansion_ids)

        def after_delete():
            if expansion_ids:
                recount = cls.recount_default_owners_later(expansion_ids, resource_type)

                def committed():
                    cls.mark_health_not_current(expansion_ids)
                    recount()
                transaction.on_commit(committed)
        return after_delete

    # this thread's deletes' recounts: {'ran': once its commit runs them, 'done': {(expansion id, type) recounted}}
    _recount_batch = threading.local()

    @classmethod
    def recount_default_owners_later(cls, expansion_ids, resource_type):
        """What recounts, once members left these expansions and that committed, the collection versions they're the
        default of then, as a switch may come first. Run from a delete's commit hook, which a rolled back savepoint
        drops with it. The hooks of a commit share a batch, so each expansion is recounted once however many ask"""
        batch = getattr(cls._recount_batch, 'value', None)
        if batch is None or batch['ran']:
            batch = cls._recount_batch.value = {'ran': False, 'done': set()}

        def recount():
            batch['ran'] = True
            ids = [_id for _id in expansion_ids if (_id, resource_type) not in batch['done']]
            if not ids:
                return
            batch['done'].update((_id, resource_type) for _id in ids)
            for version in Collection.objects.filter(id__in=cls.objects.filter(
                    id__in=ids, collection_version__expansion_uri=F('uri')).values('collection_version_id')):
                getattr(version, f'update_{resource_type}_count')()
        return recount

    @classmethod
    def mark_health_out_of_date_for_members(cls, resource_type, member_ids):
        """A member leaving or re-entering HEAD changes its class. The default expansions holding it are marked out
        of date, and each that wasn't already is recomputed, as a frozen release would otherwise never be"""
        if not member_ids:
            return
        expansion_ids = list(cls.objects.filter(
            collection_version__expansion_uri=F('uri'), **{f'{resource_type}__id__in': member_ids}
        ).values_list('id', flat=True).distinct())
        if not expansion_ids:
            return
        if not cls.is_health_on():
            cls.mark_health_not_current(expansion_ids)
            return
        expansions = cls.objects.filter(id__in=expansion_ids)
        # bumped first, as mark_health_out_of_date does, then the ones not already out of date are flipped and queued
        expansions.update(health_revision=F('health_revision') + 1)
        queued_ids = list(expansions.exclude(health_is_current=False).values_list('id', flat=True))
        cls.objects.filter(id__in=queued_ids).update(health_is_current=False)
        for expansion_id in queued_ids:
            cls.queue_health_recompute(expansion_id)

    def mark_health_out_of_date(self):
        """Marks the health out of date and queues one recompute, however many changes follow before it runs. With the
        toggle off it is only marked not current, so the backfill finds it once health is on again"""
        expansions = Expansion.objects.filter(id=self.id)
        bump = F('health_revision') + 1
        if not self.is_health_on():
            expansions.update(health_is_current=None, health_revision=bump)
            self.health_is_current = None
            return
        self.health_is_current = False
        # bumped on its own first, so a run that read the old revision can't then store its result as current
        expansions.update(health_revision=bump)
        if expansions.exclude(health_is_current=False).update(health_is_current=False):
            self.queue_health_recompute(self.id)

    def record_build_failed(self, **unchanged):
        """
        Its build failed: it's no longer processing, so it can be re-evaluated, and it says it may be partial.
        unchanged: what the row must still hold, or it's left as it is. Whether it was recorded.
        """
        build_failed_at = timezone.now()
        if not Expansion.objects.filter(id=self.id, **unchanged).update(
                is_processing=False, build_failed_at=build_failed_at, build_queued_at=None):
            return False
        self.is_processing = False
        self.build_failed_at = build_failed_at
        self.build_queued_at = None
        return True

    @classmethod
    def fail_abandoned_builds(cls):
        """
        Fails the expansions processing past the grace period that no build will end: none is queued or running for
        them, and their version, whose seed may build one, isn't processing. Else they'd stay processing for good.
        """
        since = timezone.now() - timezone.timedelta(seconds=settings.LOST_TASK_GRACE_SECONDS)
        failed = []
        for expansion in cls.objects.filter(is_processing=True, updated_at__lt=since).select_related(
                'collection_version'):
            # only as read: a build that ended, or a re-evaluation that began, since then is left as it is
            if not expansion.has_build_to_run() and expansion.record_build_failed(
                    is_processing=True, updated_at=expansion.updated_at):
                logger.warning('Expansion %s was processing with no build left to run: failed', expansion.uri)
                failed.append(expansion.id)
        return failed

    def has_build_to_run(self):
        """
        A build of it is queued or running: a build task naming it, or a recent one naming none (queued before builds
        named their expansion), which may be its own
        """
        if self.collection_version.is_processing:
            return True
        builds = Task.objects.filter(
            name__iendswith=SEED_EXPANSION_TASK_NAME, state__in=Task.UNFINISHED_STATES)
        unnamed_since = max(
            self.created_at, timezone.now() - timezone.timedelta(seconds=settings.UNNAMED_BUILD_MAX_AGE_SECONDS))
        return builds.filter(
            models.Q(args__contains=[self.id]) | models.Q(args__isnull=True, created_at__gte=unnamed_since)).exists()

    @classmethod
    def get_stuck(cls):
        """Processing, and not updated for over STUCK_WORK_SECONDS"""
        return cls.objects.filter(
            is_processing=True, updated_at__lt=timezone.now() - timezone.timedelta(seconds=settings.STUCK_WORK_SECONDS))

    def clear_build_failed(self):
        if Expansion.objects.filter(id=self.id, build_failed_at__isnull=False).update(build_failed_at=None):
            self.build_failed_at = None

    def clear_processing(self, full_save=False):
        if self.is_processing:
            self.is_processing = False
            if full_save:
                self.save()
            else:
                self.save(update_fields=['is_processing'])
            self.clear_build_queued()

    def get_legacy_memberships(self):
        """(concept id, source version id) for each concept member of an expansion that doesn't keep versions apart: in
        the versions it recorded for the concept's source that contain that concept version, else where
        unrecorded_placements puts it"""
        members = self.concepts
        recorded = set(self.explicit_source_versions.values_list('id', flat=True)) | set(
            self.evaluated_source_versions.values_list('id', flat=True))
        pairs = set(Concept.sources.through.objects.filter(
            source_id__in=recorded, concept_id__in=members.values('id')).values_list(
            'concept_id', 'source_id')) if recorded else set()
        at_head, elsewhere = Expansion.get_unrecorded_placements(members, recorded)
        return pairs | set(at_head.values_list('id', 'parent_id')) | set(elsewhere.values_list(
                'concept_id', 'source_id'))

    @staticmethod
    def get_unrecorded_placements(members, recorded_ids):
        """
        For the concept members (a queryset) of an expansion that doesn't keep versions apart that no version it
        recorded holds: (those in their source's HEAD, (concept id, source version id) links for the others). A member
        is in its source's HEAD when HEAD holds it; else in each live release (released, active, not retired) that holds
        it, as a row only a release holds is that release's, not HEAD's; else in each active version that holds it (a
        draft or a retired release); else, when none does (an older row OCL keeps for what took it), in its source's
        HEAD.
        """
        links = Concept.sources.through.objects
        active = links.filter(source__is_active=True).exclude(source__version=HEAD)
        live = models.Q(source__released=True, source__retired=False)
        unrecorded = members.exclude(sources__id__in=recorded_ids) if recorded_ids else members
        at_head = Exists(links.filter(concept_id=OuterRef('id'), source_id=OuterRef('parent_id'))) | ~Exists(
            active.filter(concept_id=OuterRef('id')))
        elsewhere = unrecorded.exclude(at_head)
        in_live = Exists(active.filter(live, concept_id=OuterRef('id')))
        return unrecorded.filter(at_head), active.filter(
            models.Q(live, concept_id__in=elsewhere.filter(in_live).values('id')) |
            models.Q(concept_id__in=elsewhere.exclude(in_live).values('id')))


class EvaluatedImport:
    """
    An imported version's expansion as an evaluation in a rolled-back transaction built it, read before the rollback:
    what a value set reference reads in place of that expansion, and what reading it by version needs
    (ImportedValueSet): its parameters, how it was built, the versions it recorded,
    its members and their memberships
    """
    id = None

    def __init__(self, expansion):
        self.collection_version = expansion.collection_version
        self.parameters = dict(expansion.parameters or {})
        self.built_with = expansion.built_with
        self.versions_apart = Expansion.objects.filter(id=expansion.id).values_list(
            'versions_apart', flat=True).first()
        self.unresolved_repo_versions = list(expansion.unresolved_repo_versions or [])
        self.ids = {
            relation: list(getattr(expansion, relation).values_list('id', flat=True)) for relation in (
                'concepts', 'mappings', 'explicit_source_versions', 'evaluated_source_versions',
                'explicit_collection_versions', 'evaluated_collection_versions')}
        self.memberships = list(ConceptMembership.objects.filter(expansion_id=expansion.id).values(
            'concept_id', 'source_version_id'))

    @staticmethod
    def get_system_version_namespace(owner_url):
        return Expansion.get_system_version_namespace(owner_url)

    def apply_parameters(self, queryset, is_concept_queryset):
        """As Expansion.apply_parameters: its parameters and the imported version's own rule on retired concepts"""
        return ExpansionParameters.of_version(self.parameters, is_concept_queryset, self.collection_version).apply(
            queryset)

    @property
    def concepts(self):
        return Concept.objects.filter(id__in=self.ids['concepts'])

    @property
    def mappings(self):
        return Mapping.objects.filter(id__in=self.ids['mappings'])

    @property
    def explicit_source_versions(self):
        from core.sources.models import Source
        return Source.objects.filter(id__in=self.ids['explicit_source_versions'])

    @property
    def evaluated_source_versions(self):
        from core.sources.models import Source
        return Source.objects.filter(id__in=self.ids['evaluated_source_versions'])

    @property
    def explicit_collection_versions(self):
        return Collection.objects.filter(id__in=self.ids['explicit_collection_versions'])

    @property
    def evaluated_collection_versions(self):
        return Collection.objects.filter(id__in=self.ids['evaluated_collection_versions'])


class ValueSetImports:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """
    How an expansion evaluated under FHIR's rules (ExpansionEvaluation.fhir_rules) reads the value sets its references
    import. Without those rules a value set reference reads the imported version's default expansion, as it always has.

    - Version parameters reach imported value sets. An imported version is evaluated under the version parameters of the
      expansion importing it, each as it resolves in that expansion's namespace, ahead of the version parameters of the
      imported version's own default expansion (for a repository both name, the importer's count), and from that default
      expansion's locks: what the parameters don't change stays as it was. An importer's entry that names no repository
      in its own namespace doesn't reach the import. Its default expansion is read as it is only when nothing the
      importer brings would change it:
      (1) every source version it used resolves the same: none it reached by a URL the evaluation has content of its
          own for (ExpansionEvaluation.has_own: a canonical a request carries), as its references and parameters name
          them; none of a repository whose version force-system-version fixes to another; none check-system-version
          doesn't name; and none of a repository its references name without a version that system-version, else
          check-system-version, gives another version. Its references tell which it chose, not how it recorded them: an
          expansion built before OCL told the two apart recorded both as named;
      (2) nothing it recorded as unresolved is something the evaluation can now resolve: a URL it has content of its own
          for, or a repository a version parameter names;
      (3) it kept versions apart (MemberVersions), or used one version of each source;
      (4) it read no other value set. An expansion records which value set versions it read, not what they held then, so
          nothing about what it took from them, however deep (the versions they used, their loops), can be checked: such
          an expansion is always evaluated again, from what those value sets hold now.
      (5) no code system supplement applies, where it's evaluated now, to a source version it used
          (ExpansionEvaluation.supplements_for: one the request names, one the version declares, or one applied by
          default): a filter on a property a supplement declares reads its values (core.sources.supplements), which its
          default expansion, built without them, didn't.
      Of an expansion OCL built before it recorded what it used, the references say: for (3) and (5), of a source it
      recorded no version of, the versions they resolve to; for (4), whether one names a value set it recorded nothing
      about.
      Otherwise the imported version's references are evaluated again, in an expansion that isn't kept
      (Expansion.build_at_request_time). Within an evaluation open at request time that expansion lasts as long as the
      evaluation; otherwise it's built in one opened for it, rolled back once its members are read (EvaluatedImport).
      What the importer's version parameters cause in it (a failed version check, a parameter naming no version that
      exists) is recorded on the importing expansion too, marked with the value set it came through (`via`) and the
      route of value sets it came by (`via_path`, each [url, namespace], outermost first, and `via_versions`, the value
      set versions it reached by them): a reader sees what it is only when they can view each of those versions. What a
      value set the evaluation built under the same parameters (a carried one) found is recorded alike.
    - A value set that leads back to itself is refused. An import of a value set version whose evaluation leads back to
      a version being evaluated (the one being built, or one importing it), or to itself, directly or through others,
      adds nothing and is recorded as such (REFERENCE_VALUESET_LOOP). A version reached twice by two routes is not a
      loop. Versions are what's identified, as each import names or resolves one (under the parameters that reach it): a
      version importing an earlier release of its own collection doesn't loop unless that release leads back. Adding a
      reference whose import leads back to the collection version it's added to is refused (Collection.add_references).
      An expansion that reuses its references' saved results checks for loops only (`evaluates` False).

    The value sets one expansion's references import, as it reads them under FHIR's rules (as above).
    `collection_version` is the version being evaluated; `parameters`, the expansion's parameters (their version
    parameters resolving in its namespace). With `evaluates` False it only checks for loops, and reads each import's
    default expansion as it is. `root`: the one this answers for, as the imports of one of its imports. `falls_back`:
    the expansion's system_versions_that_fall_back.
    """

    def __init__(  # pylint: disable=too-many-arguments
            self, evaluation, collection_version, parameters, evaluates=True, root=None, chain=None, falls_back=()):
        self.evaluation, self.collection_version, self.evaluates = evaluation, collection_version, evaluates
        self.parameters = ExpansionParameters.version_parameters(parameters)
        self.falls_back = falls_back
        self.root = root or self
        # the versions being evaluated, outermost first: an import leading back to one loops
        self.chain = tuple(chain) if chain else (*evaluation.import_chain, collection_version.id)
        # (version id, the codes the evaluation was narrowed to): what its importers read (its default expansion, or one
        # evaluated here), or None
        self.read = {}
        # those of them built under these parameters by this evaluation: what the parameters caused there counts here
        self.reporting_ids = set()
        self._children, self._inner, self._looping, self._imports = {}, {}, {}, None
        if root is None:  # shared by all it answers for
            self._defaults, self._namespaces, self._contexts = {}, {}, {}
            self.originals = {}  # an entry as rewritten for another namespace: the entry it was given as

    @cached_property
    def namespace(self):
        return self.namespace_of(self.collection_version)

    def namespace_of(self, version):
        namespaces = self.root._namespaces  # pylint: disable=protected-access
        if version.id not in namespaces:
            namespaces[version.id] = Expansion.get_system_version_namespace(version.parent_url)
        return namespaces[version.id]

    @cached_property
    def rules(self):
        """The expansion's version parameters (core.collections.version_rules), or None when it gives none"""
        if not any(self.parameters.values()):
            return None
        return VersionRules(self.evaluation, self.namespace, self.parameters)

    @cached_property
    def signature(self):
        return json.dumps(self.parameters, sort_keys=True)

    def default_expansion(self, version):
        defaults = self.root._defaults  # pylint: disable=protected-access
        if version.id not in defaults:
            defaults[version.id] = version.expansion if version.expansion_uri else None
        return defaults[version.id]

    # --- the parameters an import is evaluated under ---
    def parameters_for(self, version):
        """What an imported version is evaluated under: its default expansion's parameters, with this expansion's
        version parameters, as they resolve in its namespace, ahead of its own"""
        stored = self.default_expansion(version)
        own = ExpansionParameters.normalize_keys(dict(stored.parameters or {})) if stored else {}
        given = ExpansionParameters.version_parameters(own)
        namespace = self.namespace_of(version)
        for name in PARAMETERS:
            inherited = [self.in_namespace(name, entry, namespace) for entry in self.parameters[name]]
            # once each, so parameters met again around a loop don't grow
            entries = list(dict.fromkeys([*(entry for entry in inherited if entry), *given[name]]))
            if entries:
                own[name] = ','.join(entries)
            else:
                own.pop(name, None)
        return own

    def falls_back_in(self, version):
        """The system-version entries an imported version is evaluated under (parameters_for) that fall back
        (Expansion.system_versions_that_fall_back): its own lock's, and this expansion's that do here, however the
        imported one was built, so a lock's reach every value set below it. Not one this expansion gives as a parameter:
        naming no version that exists, it leaves a reference unresolved"""
        stored = self.default_expansion(version)
        own = stored.system_versions_that_fall_back if stored else set()
        namespace = self.namespace_of(version)
        inherited = {}
        for entry in self.parameters[SYSTEM_VERSION]:  # the first counts where two read alike there, as in the rules
            inherited.setdefault(self.in_namespace(SYSTEM_VERSION, entry, namespace), entry in self.falls_back)
        return {entry for entry in own if inherited.get(entry, True)} | {
            entry for entry, falls_back in inherited.items() if entry and falls_back}

    def in_namespace(self, name, entry, namespace):
        """An entry as it names its repository in `namespace`: as given, or, where it would name another repository
        there (each owner's URL registry resolves canonicals its own way), by the OCL path of the one it names here.
        None when it names no repository here: it doesn't reach an import"""
        if namespace == self.namespace:
            return entry
        klass = VersionRules.repository_class(name)
        url, spec = split_canonical(entry)
        key = self.evaluation.repository_of(klass, url, self.namespace)  # a version it names may not exist
        if key is None:
            return None
        if self.evaluation.repository_of(klass, url, namespace) == key:
            return entry
        found, _ = self.evaluation.resolve(klass, url, self.namespace)
        if not found.id:
            return entry
        rewritten = f'{found.versioned_object_url}|{spec}' if spec else found.versioned_object_url
        if self.evaluation.repository_of(klass, rewritten, namespace) != found.repository_key:
            return entry
        self.root.originals[rewritten] = self.root.originals.get(entry, entry)
        return rewritten

    def child(self, version):
        """The imports of an imported version, as evaluating it here reads them: under parameters_for it. One for each
        version and parameters, whatever route reaches it, so each reads its imports once"""
        if version.id not in self._children:
            parameters = self.parameters_for(version)
            contexts = self.root._contexts  # pylint: disable=protected-access
            key = (version.id, json.dumps(ExpansionParameters.version_parameters(parameters), sort_keys=True))
            if key not in contexts:
                contexts[key] = ValueSetImports(self.evaluation, version, parameters, evaluates=False, root=self.root)
            self._children[version.id] = contexts[key]
        return self._children[version.id]

    def inner(self, version):
        """The imports of an imported version as its own evaluation here reads them, evaluating what can't be read as
        it is: for its references evaluated again at another version (MemberVersions)"""
        if version.id not in self._inner:
            self._inner[version.id] = ValueSetImports(
                self.evaluation, version, self.parameters_for(version), root=self.root,
                chain=(*self.chain, version.id), falls_back=self.falls_back_in(version))
        return self._inner[version.id]

    # --- loops ---
    def imports(self):
        """The value set versions the references of the version this answers for import, as its evaluation resolves
        them: each reference's own viewer able to view them"""
        if self._imports is None:
            stored = self.default_expansion(self.collection_version)
            # as Expansion.add_references reads them for an expansion built from that one (build_at_request_time)
            locks = list(stored.evaluated_collection_versions.filter(is_active=True).order_by('-id')) if (
                stored and stored.built_with) else None
            value_set_versions = self.rules.value_set_versions if self.rules and self.parameters[
                DEFAULT_VALUESET_VERSION] else None
            found = {}
            references = self.collection_version.references.filter(valueset__isnull=False).order_by('id')
            for reference in references:
                if not reference.valueset:
                    continue
                reference.set_evaluation(self.evaluation)
                if not reference.namespace:
                    reference.__dict__['resolution_namespace'] = self.namespace
                reference.set_valueset_locks(locks, value_set_versions)
                for imported in reference.resolve_valueset_versions:
                    if imported.id in reference.viewable_valueset_version_ids:
                        found.setdefault(imported.id, imported)
            self._imports = list(found.values())
        return self._imports

    def leads_back(self, version):
        """Whether evaluating an import of `version` here loops: it leads back to a version being evaluated, or to
        itself, directly or through others"""
        if version.id not in self._looping:
            self._looping[version.id] = self.visit(version, set(self.chain), {})  # its route leads back too
        return self._looping[version.id]

    def visit(self, version, open_ids, loop_free):
        """Depth first, `open_ids` the versions on the route here, from the versions being evaluated; `loop_free`,
        {(version id, the parameters reaching it): the versions it leads to} for those found to lead nowhere back, which
        another route loops through when one of those versions is on it"""
        if version.id in open_ids:
            return True
        child = self.child(version)
        key = (version.id, child.signature)
        if key in loop_free:
            return bool(loop_free[key] & open_ids)
        self.evaluation.check_deadline()
        open_ids.add(version.id)
        reached = {version.id}
        for imported in child.imports():
            if child.visit(imported, open_ids, loop_free):
                return True
            reached |= loop_free[(imported.id, child.child(imported).signature)]
        open_ids.discard(version.id)
        loop_free[key] = frozenset(reached)
        return False

    def leads_to(self, version, target_id):
        """Whether evaluating `version` here reaches the version `target_id`, directly or through others"""
        return self.reaches(version, target_id, set(), {})[0]

    def reaches(self, version, target_id, open_ids, not_reaching):
        """
        Depth first: (whether it reaches the target, the versions on the route that cut its walk short). A version on
        the route again is a loop elsewhere, which evaluation refuses anyway. `not_reaching`: {(version id, the
        parameters reaching it): what cut it short}, reused only while all of those are on the route again
        """
        if version.id == target_id:
            return True, frozenset()
        if version.id in open_ids:
            return False, frozenset((version.id,))
        child = self.child(version)
        key = (version.id, child.signature)
        if key in not_reaching and not_reaching[key] <= open_ids:
            return False, not_reaching[key]
        self.evaluation.check_deadline()
        open_ids.add(version.id)
        cut_by = set()
        try:
            for imported in child.imports():
                found, cut = child.reaches(imported, target_id, open_ids, not_reaching)
                if found:
                    return True, frozenset()
                cut_by |= cut
        finally:
            open_ids.discard(version.id)
        cut_by.discard(version.id)
        not_reaching[key] = frozenset(cut_by)
        return False, not_reaching[key]

    # --- reading or evaluating ---
    def expansion_of(self, version):
        """What an import of `version` that doesn't loop reads: its default expansion when that may be read as it is
        (or when this only checks for loops), else one evaluated here; None when it has no default expansion"""
        key = (version.id, self.evaluation.narrowing)
        if key not in self.read:
            stored = self.default_expansion(version)
            built_with = self.evaluation.built.get(stored.id) if stored else None
            if stored is None or not self.evaluates:
                self.read[key] = stored
            elif built_with is not None and built_with == (self.signature, self.evaluation.narrowing):
                # a carried one, built for the request under the same parameters and narrowing
                self.read[key] = stored
                self.reporting_ids.add(version.id)
            elif built_with is None and self.is_stable(version, stored):
                self.read[key] = stored
            else:
                self.read[key] = self.evaluate(version)
                self.reporting_ids.add(version.id)
        return self.read[key]

    def read_of(self, version):
        """What its importers read of `version` under the evaluation's narrowing, else as not narrowed (as a reference
        with a cascade reads it)"""
        return self.read.get((version.id, self.evaluation.narrowing), self.read.get((version.id, None)))

    def is_stable(self, version, stored):
        """Whether a version's default expansion may be read as it is: (1) to (5) in the module's list"""
        return not self.read_value_sets(version, stored) and \
            (stored.versions_apart or self.uses_one_version_per_source(version, stored)) and \
            not self.uses_own_url(version, stored) and \
            self.versions_hold(version, stored) and not self.resolves_now(stored) and \
            not self.supplemented(version, stored)

    def supplemented(self, version, stored):
        """(5): whether a supplement applies, where the version is evaluated now, to a source version its default
        expansion used; nothing is read when none may (ExpansionEvaluation.asks_supplements)"""
        return self.evaluation.asks_supplements(version) and any(
            self.evaluation.supplements_for(base, version) for base in self.source_versions_used(version, stored))

    @staticmethod
    def read_value_sets(version, stored):
        """(4): whether its default expansion read another value set: one it recorded, or, when it recorded nothing
        about any, one its references name"""
        if stored.recorded_explicit_collection_versions or stored.recorded_evaluated_collection_versions:
            return True
        return not any(entry.get('type') == 'reference.valueset' for entry in stored.unresolved_repo_versions or []) \
            and any(url for valueset in version.references.filter(valueset__len__gt=0).values_list(
                'valueset', flat=True).order_by().distinct() for url in valueset)

    def source_versions_used(self, version, stored):
        """The source versions its default expansion used: those it recorded, and, of a source it recorded nothing
        about (neither a version nor that it couldn't be resolved), those its references resolve to"""
        from core.sources.models import Source
        used = stored.recorded_source_versions
        known = {used_version.repository_key for used_version in used} | {
            self.evaluation.repository_of(Source, entry['url'], entry.get('namespace'))
            for entry in stored.unresolved_repo_versions or [] if entry.get('type') == 'reference.system'}
        named = version.references.filter(system__isnull=False).values('system', 'namespace').order_by().distinct()
        if named.count() <= len(known):
            return used
        return used + [resolved for resolved in ImportedValueSet(None, version, stored).resolve_references()
                       if resolved.repository_key not in known]

    def uses_one_version_per_source(self, version, stored):
        versions = {}
        for used in self.source_versions_used(version, stored):
            versions.setdefault(used.repository_key, set()).add(used.id)
        return all(len(ids) == 1 for ids in versions.values())

    def uses_own_url(self, version, stored):
        """Whether the version's references, or its default expansion's version parameters, name a URL the evaluation
        has content of its own for: what they reached by it may be another repository now"""
        from core.sources.models import Source
        urls = []
        for system, valuesets in version.references.values_list('system', 'valueset'):
            urls += [(Source, system)] if system else []
            urls += [(Collection, valueset) for valueset in valuesets or [] if valueset]
        urls += [(VersionRules.repository_class(
                name), entry) for name, entries in ExpansionParameters.version_parameters(stored.parameters).items()
                 for entry in entries]
        return any(self.evaluation.has_own(klass, split_canonical(url)[0]) for klass, url in urls)

    def keys_of(self, klass, url, namespace):
        """What a URL read in `namespace` names a repository by in the version parameters, as
        VersionRules.keys_of names a reference's code system: its repository, and its canonical URL if it is one"""
        repository = self.evaluation.repository_of(klass, url, namespace) if url else None
        return repository, VersionRules.canonical_key(url, repository)

    def versions_hold(self, version, stored):
        """(1): for each of the version's references to a code system, the version the version parameters now give it,
        as an evaluation of them would (VersionRules.rule_for, by the reference's own keys), is one its default
        expansion used, and check-system-version names each it used of that code system"""
        rules = self.rules
        if rules is None or not (rules.force or rules.system_version or rules.check):
            return True
        namespace = self.namespace_of(version)
        # its own force-system-version, which may have taken a reference elsewhere, as its build applied it
        own = ExpansionParameters.version_parameters(stored.parameters)
        own_rules = VersionRules(self.evaluation, namespace, own) if own[FORCE_SYSTEM_VERSION] else None
        used = list({used_version.id: used_version for used_version in stored.recorded_source_versions}.values())
        for system, reference_version, resource_version, reference_namespace in version.references.exclude(
                system=None).values_list('system', 'version', 'resource_version', 'namespace').distinct():
            reference = CollectionReference(
                system=system, version=reference_version, resource_version=resource_version,
                namespace=reference_namespace)
            reference.set_evaluation(self.evaluation)
            reference.__dict__['resolution_namespace'] = reference_namespace or namespace
            own_force = bool(own_rules and own_rules.force.find(*own_rules.keys_of(reference)))
            if rules.applies_to(reference) and not self.reference_holds(rules, reference, used, own_force):
                return False
        return True

    @staticmethod
    def reference_holds(rules, reference, used, own_force=False):
        """Whether a version parameter that applies to a reference leaves it as it was: the one source version `used`
        of its code system is the version the rules give it, and one check-system-version names. When it used none
        or several (versions kept apart), or its expansion's own force-system-version applies to it and may have taken
        it elsewhere (`own_force`), which it used can't be told, so it doesn't hold"""
        rule = rules.rule_for(reference)
        check = rules.check.find(*rules.keys_of(reference))
        if not rule and not check:
            return True
        if own_force:
            return False
        repository = reference.system_repository
        in_its_system = [used_version for used_version in used if used_version.repository_key == repository]
        if len(in_its_system) != 1:
            return False
        used_version = in_its_system[0]
        if rule and (rule.version is None or rule.version.id != used_version.id):
            return False
        return not check or bool(check.spec and version_matches(check.spec, used_version.version))

    def resolves_now(self, expansion):
        """(2): whether something it recorded as unresolved is what the evaluation's own content or a version
        parameter names"""
        from core.sources.models import Source
        rules = self.rules
        for entry in expansion.unresolved_repo_versions or []:
            entry_type, url = entry.get('type'), entry.get('url')
            klass = {'reference.system': Source, 'reference.valueset': Collection}.get(entry_type)
            if not klass or not url:
                continue
            if self.evaluation.has_own(klass, split_canonical(url)[0]):
                return True
            if rules is None:
                continue
            named = [rules.force, rules.system_version, rules.check] if klass is Source else [rules.value_set_versions]
            if any(named) and any(given.find(*self.keys_of(klass, url, entry.get('namespace'))) for given in named):
                return True
        return False

    def evaluate(self, version):
        """The imported version's references evaluated again, in an expansion that isn't kept (the module says how)"""
        stored = self.default_expansion(version)
        parameters, falls_back = self.parameters_for(version), self.falls_back_in(version)
        if self.evaluation.is_request_time:
            # what it holds, narrowed to the codes its evaluation is (ExpansionEvaluation.narrowed_to)
            key = (version.id, json.dumps(parameters, sort_keys=True, default=str), frozenset(falls_back),
                   self.evaluation.narrowing)
            if key not in self.evaluation.imports:  # not again for another expansion of this evaluation
                with self.evaluation.importing((*self.chain, version.id)):
                    self.evaluation.imports[key] = Expansion.build_at_request_time(
                        version, self.evaluation, parameters, locks_of=stored, falls_back=falls_back)
            return self.evaluation.imports[key]
        # nothing it evaluates is kept, and it's evaluated as the stored build is, as its collection's owner
        with self.evaluation.at_request_time(for_caller=False), self.evaluation.importing((*self.chain, version.id)):
            return EvaluatedImport(
                Expansion.build_at_request_time(
                    version, self.evaluation, parameters, locks_of=stored, falls_back=falls_back))

    def is_own_rule(self, entry, parameter):
        """Whether `parameter` is this expansion's rule for the repository an entry names, not only its text"""
        from core.sources.models import Source
        rules = self.rules
        if rules is None:
            return False
        is_value_set = entry.get('type') == 'reference.valueset'
        keys = self.keys_of(Collection if is_value_set else Source, entry.get('url'), entry.get('namespace'))
        named = [rules.value_set_versions] if is_value_set else [rules.force, rules.system_version, rules.check]
        rules_found = [rules_of.find(*keys) for rules_of in named]
        return any(rule and rule.entry == parameter for rule in rules_found)

    def checks(self, entry):
        """Whether a failed version check is this expansion's own, for the repository the entry's reference used"""
        from core.sources.models import Source
        if not self.rules:
            return False
        # the version it used may be another repository's with the same canonical URL
        used = Source.objects.filter(id=entry.get('version_id')).first()
        rules = [self.rules.check.find(*keys) for keys in (
            self.keys_of(Source, entry.get('system'), entry.get('namespace')), [used.repository_key if used else None])]
        return any(rule and rule.spec == entry.get('check') for rule in rules)

    def entries_of(self, reference):
        """What evaluating a reference's imports again found that this expansion's version parameters caused (a failed
        version check, a parameter naming no version that exists), marked with the value set it came through"""
        given = {entry for entries in self.parameters.values() for entry in entries}
        originals = self.root.originals
        found = []
        for valueset, version in reference.resolved_valuesets:
            if version.id not in self.reporting_ids:
                continue
            for entry in self.read_of(version).unresolved_repo_versions or []:
                if entry.get('type') not in PROPAGATED_TYPES:
                    continue
                if entry.get('type') == VERSION_CHECK_FAILED_TYPE:
                    if not self.checks(entry):
                        continue
                    propagated = entry
                else:
                    parameter = entry.get('parameter')
                    parameter = originals.get(parameter, parameter)
                    if parameter not in given or not self.is_own_rule(entry, parameter):
                        continue
                    propagated = {**entry, 'parameter': parameter}
                found.append({
                    **propagated, 'via': valueset,
                    'via_path': [[valueset, reference.resolution_namespace], *(entry.get('via_path') or [])],
                    'via_versions': [version.id, *(entry.get('via_versions') or [])]})
        return found


class ExpansionParameters:
    ACTIVE = 'activeOnly'
    TEXT_FILTER = 'filter'
    EXCLUDE_SYSTEM = 'exclude-system'
    INCLUDE_SYSTEM = 'system-version'
    DATE = 'date'
    # the keys an expansion stores by default, and default-valueset-version, which OCL's rules apply too; any other
    # key is rejected on create
    SUPPORTED = (*default_expansion_parameters(), DEFAULT_VALUESET_VERSION)
    # keys only FHIR's rules apply (VersionRules), so accepted only under them
    FHIR_RULES_ONLY = (VERSIONS_MATCH, WILDCARD_SYSTEM_VERSION)
    # version parameters, whose value is a list of url|version entries, each naming a repository version
    VERSION_PINS = (INCLUDE_SYSTEM, FORCE_SYSTEM_VERSION, WILDCARD_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION)
    # those given beside parameters_from that override what it gives entry by entry (CRMI's manifest overrides)
    ENTRY_MERGED = (INCLUDE_SYSTEM, FORCE_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION)

    def __init__(self, parameters, is_concept_queryset=True, retired_left_out=False):
        """
        retired_left_out: the collection version's own rule (Collection.include_retired False) leaves retired concepts
        out as activeOnly does, while the parameters keep the activeOnly they were given
        """
        self.parameters = parameters or {}
        self.parameter_classes = {}
        self.before_filters = {}
        self.is_concept_queryset = is_concept_queryset
        self.to_parameter_classes()
        if retired_left_out:
            self.parameter_classes[self.ACTIVE] = ExpansionActiveParameter(value=True)

    @classmethod
    def of_version(cls, parameters, is_concept_queryset, collection_version):
        """An expansion's parameters, with its collection version's own rule on retired concepts"""
        return cls(parameters, is_concept_queryset, cls.leaves_retired_out(collection_version))

    @staticmethod
    def leaves_retired_out(collection_version):
        """Whether a collection version's own rule leaves retired concepts out of what it's evaluated to"""
        return get(collection_version, 'include_retired') is False

    @property
    def reads_members(self):
        """Whether applying them reads expansions' members: exclude-system and date match by membership in the value
        sets they name, which can include the expansion being built"""
        parameters = self.normalize_keys(self.parameters)
        return bool(get(parameters, self.EXCLUDE_SYSTEM) or get(parameters, self.DATE))

    @staticmethod
    def normalize_keys(parameters):
        """The parameters with spaces dropped from their keys, as they are read. A key written without spaces wins
        over the same key written with them."""
        if not isinstance(parameters, dict):
            return parameters
        normalized = {}
        for key, value in parameters.items():
            _key = key.replace(' ', '') if isinstance(key, str) else key
            if _key not in normalized or _key == key:
                normalized[_key] = value
        return normalized

    @classmethod
    def versions_match(cls, parameters):
        """An expansion's versionsMatch: 'true', 'false', or None when it gives neither"""
        value = (cls.normalize_keys(parameters) if isinstance(parameters, dict) else {}).get(VERSIONS_MATCH)
        value = str(value).strip().lower() if value is not None else None
        return value if value in ('true', 'false') else None

    @classmethod
    def get_unsupported_keys(cls, parameters):
        """The keys no expansion stores; one only FHIR's rules apply unless the default evaluation follows them, which
        is asked only when such a key is given"""
        if not isinstance(parameters, dict):
            return []
        unsupported = [key for key in parameters if key not in cls.SUPPORTED]
        if set(unsupported) & set(cls.FHIR_RULES_ONLY) and ExpansionEvaluation().fhir_rules:
            unsupported = [key for key in unsupported if key not in cls.FHIR_RULES_ONLY]
        return unsupported

    @classmethod
    def merge_entries(cls, key, inherited, given, namespace):
        """`given`'s entries, then each of `inherited`'s naming a code system (a value set, for
        default-valueset-version) none of them names. As given if either isn't a list of entries, which validation
        then reads"""
        if not isinstance(given, str) or not isinstance(inherited, str):
            return given
        from core.sources.models import Source
        klass = Collection if key == DEFAULT_VALUESET_VERSION else Source
        evaluation = ExpansionEvaluation()

        def repository_of(entry):
            if is_unreadable_canonical(entry):
                return entry
            return evaluation.repository_of(klass, entry, namespace) or split_canonical(entry)[0]

        given_entries = cls.entries_of(given)
        named = {repository_of(entry) for entry in given_entries}
        return ','.join(
            [*given_entries, *(entry for entry in cls.entries_of(inherited) if repository_of(entry) not in named)])

    @staticmethod
    def entries_of(value):
        return [entry.strip() for entry in value.split(',') if entry.strip()] if isinstance(value, str) else []

    @classmethod
    def version_parameters(cls, parameters):
        """{name: [entry, ...]} of the version parameters an expansion's parameters give"""
        parameters = cls.normalize_keys(parameters or {})
        return {name: cls.entries_of(parameters.get(name)) for name in PARAMETERS}

    @classmethod
    def get_system_version(cls, parameters):
        """system-version, read as the other keys are: a stored key with spaces (system - version) counts"""
        return get(cls.normalize_keys(parameters or {}), cls.INCLUDE_SYSTEM)

    def to_parameter_classes(self):
        for parameter, value in self.normalize_keys(self.parameters).items():
            if parameter == self.ACTIVE:
                self.parameter_classes[parameter] = ExpansionActiveParameter(value=value)
            elif parameter == self.TEXT_FILTER:
                self.parameter_classes[parameter] = ExpansionTextFilterParameter(value=value)
            elif parameter == self.EXCLUDE_SYSTEM:
                self.parameter_classes[parameter] = ExpansionExcludeSystemParameter(value=value)
            elif parameter == self.DATE:
                self.parameter_classes[parameter] = ExpansionDateParameter(value=value)

    def apply(self, queryset):
        queryset = self.apply_before_filters(queryset)
        queryset = self.apply_after_filters(queryset)
        return queryset

    def apply_before_filters(self, queryset):
        self.make_before_filters()
        return queryset.filter(**self.before_filters)

    def apply_after_filters(self, queryset):
        # order of parameters matters here
        for parameter in [self.DATE, self.EXCLUDE_SYSTEM, self.TEXT_FILTER]:
            klass = get(self.parameter_classes, parameter)
            if klass and klass.after_filter:
                queryset = klass.apply(queryset, self.is_concept_queryset)
        return queryset

    def make_before_filters(self):
        for _, klass in self.parameter_classes.items():
            if klass.before_filter:
                self.before_filters = {**self.before_filters, **klass.filters}


# An expansion's version parameters, as they apply when its evaluation follows FHIR's rules (ExpansionEvaluation.
# fhir_rules). Without those rules force-system-version, check-system-version and default-valueset-version are stored
# and not applied, and system-version applies as it always has.
#
# - A code system's version, by the HL7 Terminology Ecosystem IG's order: force-system-version, else the version the
#   reference names, else system-version, else check-system-version, else OCL's default (the expansion's lock, else the
#   latest release, else HEAD). force-system-version overrides even a version the reference names. A parameter that
#   decides a reference's version but names no version that exists leaves it unresolved: it never falls back.
# - check-system-version also checks the version used: one it doesn't name is recorded as a failed check
#   (VERSION_CHECK_FAILED_TYPE), naming the version by its id too, and the reference keeps its members.
# - default-valueset-version is the version of a value set a reference names without one, ahead of the value set lock.
#   One that doesn't exist leaves the value set not found: it never falls back.
#
# Each is a comma-separated list of url|version; with the rules, a version may be a wildcard. Each applies by the
# repository its entry names, whatever URL or version a reference writes it with. One that names a canonical URL also
# applies to every reference to that canonical URL that names the same repository by it (in its own namespace, without a
# version), whichever repository with the URL the reference or the entry resolves to (VersionRules.canonical_key).
# The first entry that applies counts.
class VersionRule:
    """One parameter entry: the version it names (`spec`, decoded as the resolver reads it; perhaps a wildcard), the
    repo version that resolves to (None when none does) and its place among its parameter's entries. `falls_back`: a
    lock whose version is gone, which leaves a reference to OCL's default, as without the rules"""

    def __init__(self, entry, spec, version, index=0, falls_back=False):  # pylint: disable=too-many-arguments
        self.entry, self.spec, self.version, self.index = entry, spec, version, index
        self.falls_back = falls_back


class Rules(dict):
    """One parameter's rules, {key: VersionRule}: by the repository each entry names (VersionedModel.repository_key)
    and, for one naming a canonical URL, by that too (VersionRules.canonical_key)"""

    def find(self, *keys):
        """The rule of the first entry that names any of the keys given, None when none does"""
        found = [self[key] for key in keys if key and key in self]
        return min(found, key=lambda rule: rule.index) if found else None


class VersionRules:
    """The version parameters an expansion applies, each {repository key: VersionRule}"""

    @staticmethod
    def repository_class(parameter):
        """The kind of repository a version parameter's entries name: value sets for default-valueset-version, else code
        systems"""
        from core.sources.models import Source
        return Collection if parameter == DEFAULT_VALUESET_VERSION else Source

    @staticmethod
    def canonical_key(url, alone):
        """
        What identifies the code system or value set a canonical URL names, whichever repository with it holds the
        version asked for: FHIR's resolution serves a version named with a canonical URL from another repository with
        it when the one the resolver picks holds none so named (core.fhir.resolve, decision 9), while a reference that
        names no version resolves to the one the resolver picks. The URL as written, without a |version, and `alone`,
        the repository the URL names without a version where it's read (ExpansionEvaluation.repository_of; None when
        none): with OCL's URL registries one canonical URL may name another repository in another owner's namespace.
        None for an OCL path, which names its repository itself.
        """
        url = (url or '').split('|')[0]
        return ('canonical', url, alone) if is_canonical_uri(url) else None

    def __init__(self, evaluation, namespace, parameters, falls_back=()):  # pylint: disable=too-many-arguments
        self.evaluation, self.namespace, self.parameters = evaluation, namespace, parameters
        # the system-version entries that decide no reference's version when they don't resolve, as without the rules:
        # a lock's, whose version was deleted (Expansion.system_versions_that_fall_back)
        self.falls_back = falls_back
        self.repositories = {}  # by what a reference names, so references to one code system resolve it once

    @classmethod
    def of(cls, expansion, evaluation, system_version_differs=False, falls_back=()):
        """
        The rules an expansion's parameters give under the evaluation, or None: when it gives none the rules apply
        differently (system-version only when `system_version_differs`: an entry doesn't resolve, or two name one
        repository, where the rules take the first), or the evaluation
        doesn't follow FHIR's rules, which is asked only when it gives one.
        """
        given = ExpansionParameters.version_parameters(expansion.parameters)
        differs = [name for name in PARAMETERS if name != SYSTEM_VERSION or system_version_differs]
        if not any(given[name] for name in differs) or not evaluation.fhir_rules:
            return None
        return cls(
            evaluation, expansion.get_system_version_namespace(expansion.collection_version.parent_url), given,
            falls_back)

    @classmethod
    def value_set_versions_of(cls, expansion, evaluation):
        """Under OCL's rules, the versions default-valueset-version gives value sets, which they apply too; None when
        it gives none"""
        given = ExpansionParameters.version_parameters(expansion.parameters)
        if not given[DEFAULT_VALUESET_VERSION]:
            return None
        return cls(
            evaluation, expansion.get_system_version_namespace(expansion.collection_version.parent_url),
            given).value_set_versions

    @cached_property
    def system_version(self):
        return self.rules(SYSTEM_VERSION)

    @cached_property
    def force(self):
        return self.rules(FORCE_SYSTEM_VERSION)

    @cached_property
    def check(self):
        return self.rules(CHECK_SYSTEM_VERSION)

    @cached_property
    def value_set_versions(self):
        return self.rules(DEFAULT_VALUESET_VERSION)

    def rules(self, name):
        from core.sources.models import Source
        klass = Collection if name == DEFAULT_VALUESET_VERSION else Source
        rules = Rules()
        for index, entry in enumerate(self.parameters[name]):
            if is_unreadable_canonical(entry):
                continue  # it names no version, so it decides none, nor hides a later entry for its repository
            url, spec = split_canonical(entry)  # a canonical URL or an OCL path, |version
            version, _ = self.evaluation.resolve(klass, url, self.namespace, spec)
            if self.evaluation.hides(version):  # at request time, one its caller can't view is one not found
                version = klass()
            alone = self.evaluation.repository_of(klass, url, self.namespace) if (
                is_canonical_uri(url) or not version.id) else None
            repository = version.repository_key if version.id else alone
            spec = decode_string(spec) if spec else (version.version if version.id else None)
            # a lock whose version is gone: it still decides before check-system-version, by falling back
            rule = VersionRule(entry, spec, version if version.id else None, index, falls_back=(
                name == SYSTEM_VERSION and entry in self.falls_back and not version.id))
            for key in filter(None, (repository, self.canonical_key(url, alone))):
                rules.setdefault(key, rule)
        return rules

    def keys_of(self, reference):
        """What a reference's code system is named by in the rules: its repository, and its canonical URL if it names
        one"""
        from core.sources.models import Source
        key = (reference.system, reference.version, reference.resolution_namespace)
        if key not in self.repositories:
            alone = reference.evaluation.repository_of(Source, reference.system, reference.resolution_namespace) if \
                is_canonical_uri(split_canonical(reference.system)[0]) else None
            self.repositories[key] = (reference.system_repository, self.canonical_key(reference.system, alone))
        return self.repositories[key]

    @staticmethod
    def applies_to(reference):
        """A reference to a code system, but not one to a concept or mapping version, which keeps its own resolution"""
        return bool(reference.system) and not reference.resource_version

    def rule_for(self, reference):
        """
        The parameter that decides the version of the code system a reference names, in the IG's order:
        force-system-version; then, for a reference that names no version, system-version, then check-system-version.
        None: the reference's own version, else OCL's default.
        """
        if not self.applies_to(reference) or not (self.force or self.system_version or self.check):
            return None
        keys = self.keys_of(reference)
        forced = self.force.find(*keys)
        if forced or not reference.is_versionless_expression:
            return forced
        rule = self.system_version.find(*keys) or self.check.find(*keys)
        return None if rule and rule.falls_back else rule

    def failed_checks(self, reference, versions):
        """
        A failed check entry for each of the versions a reference used that its check-system-version doesn't name. It
        names the version by its id too (version_id): another repository may hold a version with the same URL and label,
        so what may be shown of the entry is decided by the version it names. Readers are given the entry without it
        (Expansion.get_unresolved_repo_versions_for).
        """
        rule = self.check.find(*self.keys_of(reference)) if self.check and self.applies_to(reference) else None
        if not rule:
            return []
        return [
            {
                'url': reference.expression, 'namespace': reference.resolution_namespace, 'system': reference.system,
                'version': version.version, 'check': rule.spec, 'type': VERSION_CHECK_FAILED_TYPE,
                'version_id': version.id
            }
            for version in versions if not version_matches(rule.spec, version.version)
        ]


class ExpansionParameter:
    before_filter = False   # returns db criterion, they can only be applied on DB queries
    after_filter = False   # takes queryset to run custom code or anything after

    def __init__(self, value):
        self.value = value

    def is_valid_string(self):
        return self.value and isinstance(self.value, str)


class ExpansionActiveParameter(ExpansionParameter):
    before_filter = True
    default_filters = {'is_active': True, 'retired': False}

    @property
    def filters(self):
        if self.value is True:
            return self.default_filters
        return {}


class ExpansionTextFilterParameter(ExpansionParameter):
    after_filter = True

    def apply(self, queryset, is_concept_queryset):
        if self.is_valid_string():
            pks = []
            klass = get_resource_class_from_resource_name('concept' if is_concept_queryset else 'mapping')
            document = klass.get_search_document()
            search = document.search()
            search = search.query(
                CustomESSearch.get_exact_match_criterion(
                    self.value, document.get_match_phrase_attrs(), document.get_exact_match_attrs())
            )
            for ids in id_batches(queryset, 500):
                pks += es_to_pks(es_id_in(search, ids).params(request_timeout=ES_REQUEST_TIMEOUT), len(ids))
            queryset = klass.objects.filter(id__in=set(pks)) if pks else klass.objects.none()

        return queryset


class ExpansionSystemParameter(ExpansionParameter):
    after_filter = True

    def get_criterion(self):
        criterion = models.Q(pk__in=[])  # none, unless an entry it can read names one
        for system in self.value.split(','):
            if is_unreadable_canonical(system, decodes_version=False):
                continue  # a version is compared as written, so v1%00 names the version so labelled
            canonical_url, version = split_canonical(system)
            filters = {'canonical_url': canonical_url}
            if version:
                filters['version'] = version
            criterion |= models.Q(**filters)

        return criterion

    def get_code_systems(self):
        from core.sources.models import Source
        return Source.objects.filter(self.get_criterion())

    def get_value_sets(self):
        return Collection.objects.filter(self.get_criterion())

    @staticmethod
    def filter_queryset(queryset, code_systems, value_sets):
        raise NotImplementedError

    def apply(self, queryset, _=None):
        if self.is_valid_string():
            queryset = self.filter_queryset(queryset, self.get_code_systems(), self.get_value_sets())
        return queryset


class ExpansionExcludeSystemParameter(ExpansionSystemParameter):
    @staticmethod
    def filter_queryset(queryset, code_systems, value_sets):
        criteria = models.Q()

        if code_systems.exists():
            criteria |= models.Q(sources__in=code_systems)
        if value_sets.exists():
            criteria |= models.Q(expansion_set__collection_version__in=value_sets)
        return queryset.exclude(criteria)


class ExpansionIncludeSystemParameter(ExpansionSystemParameter):
    @staticmethod
    def filter_queryset(queryset, code_systems, value_sets):
        return queryset.filter(
            models.Q(sources__in=code_systems) |
            models.Q(expansion_set__collection_version__in=value_sets)
        )


class ExpansionDateParameter(ExpansionIncludeSystemParameter):
    @staticmethod
    def get_date_filter(date):
        if date.count('-') >= 3 or date.count(":"):
            return {'revision_date': date}
        parts = date.split('-')
        filters = {'revision_date__year': parts[0]}
        if len(parts) > 1:
            filters['revision_date__month'] = parts[1]
        if len(parts) > 2:
            filters['revision_date__day'] = parts[2]

        return filters

    def get_criterion(self):
        criterion = models.Q()
        for date in self.value.split(','):
            criterion |= models.Q(**self.get_date_filter(date))

        return criterion
