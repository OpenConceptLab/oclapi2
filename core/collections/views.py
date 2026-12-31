import logging

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from pydash import get
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.generics import (
    RetrieveAPIView, DestroyAPIView, UpdateAPIView, ListAPIView,
    CreateAPIView)
from rest_framework.permissions import IsAuthenticated, IsAdminUser, SAFE_METHODS
from rest_framework.response import Response
from rest_framework.views import APIView

from core.capabilities.exceptions import WriteRefused
from core.client_configs.views import ResourceClientConfigsView
from core.collections.constants import (
    INCLUDE_REFERENCES_PARAM, CONCEPT_VERSION_ADDED_TO_COLLECTION,
    MAPPING_VERSION_ADDED_TO_COLLECTION, CONCEPT_ADDED_TO_COLLECTION_FMT, MAPPING_ADDED_TO_COLLECTION_FMT,
    DELETE_FAILURE, DELETE_SUCCESS, NO_MATCH, VERSION_ALREADY_EXISTS,
    SOURCE_MAPPINGS, VERSION_SEED_PENDING,
    UNKNOWN_REFERENCE_ADDED_TO_COLLECTION_FMT, TRANSFORM_TO_RESOURCE_VERSIONS, TRANSFORM_TO_EXTENSIONAL,
    REFERENCE_RESOLVED_TO_NOTHING_FMT, REFERENCE_VERSION_NOT_HELD_FMT, REFERENCE_VERSION_NOT_HELD,
    REFERENCE_NAMED_VERSION_NOT_HELD_FMT, REFERENCE_EXCLUDED_BY_PARAMETERS_FMT, REFERENCE_EXCLUDED_BY_PARAMETERS,
    REFERENCE_VALUESET_NOT_FOUND, REFERENCE_VALUESET_NOT_EXPANDED, REFERENCE_VALUESET_NOT_FOUND_FMT,
    REFERENCE_VALUESET_NOT_EXPANDED_FMT, REFERENCE_FILTER_NOT_APPLIED, REFERENCE_FILTER_NOT_APPLIED_FMT,
    REFERENCE_ADDED_AFTER_RELEASE_FMT, UNRESOLVED_NOT_IN_RELEASE, UNRESOLVED_NOT_FOUND, UNRESOLVED_REASON_CODES,
    UNRESOLVED_REPOSITORY_NOT_FOUND, REFERENCE_REPOSITORY_NOT_FOUND_FMT, REFERENCE_FOUND_NOTHING,
    REFERENCE_VALUESET_LOOP, REFERENCE_VALUESET_LOOP_FMT)
from core.collections.documents import CollectionDocument
from core.collections.health import ValueSetViewAccess, get_health_for, get_deleted_locks_for
from core.collections.models import Collection, CollectionReference, Expansion
from core.collections.search import CollectionFacetedSearch
from core.collections.serializers import (
    CollectionDetailSerializer, CollectionListSerializer,
    CollectionCreateSerializer, CollectionReferenceSerializer, CollectionVersionDetailSerializer,
    CollectionVersionListSerializer, CollectionVersionExportSerializer, CollectionSummaryDetailSerializer,
    CollectionVersionSummaryDetailSerializer, CollectionReferenceDetailSerializer, ExpansionSerializer,
    ExpansionDetailSerializer, ReferenceExpressionResolveSerializer, CollectionMinimalSerializer,
    CollectionSummaryFieldDistributionSerializer, CollectionSummaryVerboseSerializer,
    CollectionVersionSummaryFieldDistributionSerializer, CollectionVersionSummaryVerboseSerializer,
    CollectionVersionMinimalSerializer)
from core.collections.utils import is_version_specified
from core.common.constants import (
    HEAD, RELEASED_PARAM, PROCESSING_PARAM, OK_MESSAGE,
    INCLUDE_RETIRED_PARAM, INCLUDE_INVERSE_MAPPINGS_PARAM, ALL, LATEST, DEPRECATED_API_HEADER,
    INCLUDE_HEALTH)
from core.common.exceptions import Http409, Http405, Http400
from core.common.mixins import (
    ConceptDictionaryCreateMixin, ListWithHeadersMixin, ConceptDictionaryUpdateMixin,
    ConceptContainerExportMixin,
    ConceptContainerProcessingMixin, RepoLatestVersionMixin, RepoVersionListMixin)
from core.common.parsers import ANY_JSON_PARSER_CLASSES
from core.common.permissions import (
    CanViewConceptDictionary, CanEditConceptDictionary, HasAccessToVersionedObject,
    CanViewConceptDictionaryVersion, CanEditConceptDictionaryVersion
)
from core.common.serializers import TaskSerializer
from core.common.swagger_parameters import q_param, compress_header, page_param, verbose_param, \
    include_facets_header, sort_asc_param, sort_desc_param, updated_since_param, include_retired_param, limit_param, \
    canonical_url_param, all_versions_param, include_summary_param, include_health_param
from core.common.tasks import add_references, delete_collection, index_expansion_concepts, \
    index_expansion_mappings, seed_children_to_expansion, collection_version_compare, expansion_compare
from core.common.throttling import ThrottleUtil
from core.common.utils import compact_dict_by_values, parse_boolean_query_param, get_truthy_values, to_int, \
    drop_version
from core.common.views import BaseAPIView, BaseLogoView, ConceptContainerExtraRetrieveUpdateDestroyView
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.search import ConceptFacetedSearch
from core.concepts.views import ConceptCascadeView
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.search import MappingFacetedSearch
from core.repos.mixins import RepoExternalExportMixin, RepoListCSVMixin
from core.repos.serializers import RepoExternalExportSerializer
from core.sources.mixins import SummaryMixin
from core.tasks.mixins import TaskMixin, IndexingTaskMixin
from core.collections.reference_conversions import ReferenceConversions, CONVERSIONS, MAX_REFERENCES
from core.common.tasks import convert_references
from core.tasks.serializers import TaskBriefSerializer
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.users.models import UserProfile

logger = logging.getLogger('oclapi')


class CollectionBaseView(BaseAPIView):
    lookup_field = 'collection'
    pk_field = 'mnemonic'
    model = Collection
    permission_classes = (CanViewConceptDictionary,)
    queryset = Collection.objects.filter(is_active=True)

    def verify_scope(self):
        has_owner_scope = self.has_owner_scope()
        has_no_kwargs = self.has_no_kwargs()

        if not self.user_is_self:
            if has_no_kwargs:
                if self.request.method not in ['GET', 'HEAD']:
                    raise Http404()
            elif not has_owner_scope:
                raise Http404()

    def set_parent_resource(self):
        self.kwargs['parent_resource'] = self.parent_resource = self.get_owner_from_kwargs()

    def filter_retired_members(self, queryset):
        """A list of the collection's concepts or mappings: retired ones are left out only for includeRetired=false"""
        return queryset.filter(retired=False) if self._should_exclude_retired_from_search_results() else queryset

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context.update({'request': self.request, INCLUDE_REFERENCES_PARAM: self.should_include_references()})
        return context

    def get_detail_serializer(self, obj):
        return CollectionDetailSerializer(obj)

    def get_filter_params(self, default_version_to_head=True):
        query_params = self.request.query_params.dict()

        # a route that names a version reads it (as its search does, and as its writes act on it), so a different
        # version in the query string is refused rather than read; routes that name none read the query string's
        url_version, query_version = self.kwargs.get('version', None), query_params.get('version', None)
        if url_version and query_version and query_version != url_version:
            raise Http400(detail=f'The URL names version {url_version}; the query string names {query_version}.')
        version = url_version or query_version
        if not version and default_version_to_head:
            version = HEAD
        if version == LATEST:
            version = Collection.find_latest_release_for(
                {
                    **{'user__username': self.url_username, 'organization__mnemonic': self.kwargs.get('org')},
                    'mnemonic': self.kwargs['collection']
                }, self.request.user)
            if not version and self.request.method not in SAFE_METHODS:
                raise Http404()  # with no release, a write has nothing to write to
            version = get(version, 'version', HEAD)  # and a read answers from HEAD

        kwargs = self.kwargs.copy()
        if self.user_is_self and self.request.user.is_authenticated:
            kwargs['user'] = self.request.user.username

        return {
            **query_params.copy(), **kwargs,
            'version': version, 'include_references': self.should_include_references()
        }

    def get_queryset(self):
        return self.get_base_queryset()

    def get_base_queryset(self):
        queryset = Collection.get_base_queryset(
            compact_dict_by_values(self.get_filter_params())
        ).select_related(
            'user', 'organization'
        )

        if self.is_verbose():
            queryset = queryset.select_related('created_by', 'updated_by')

        return queryset

    def should_include_references(self):
        return self.request.query_params.get(INCLUDE_REFERENCES_PARAM, 'false').lower() == 'true'


class CollectionVersionBaseView(CollectionBaseView):
    def get_filter_params(self, default_version_to_head=False):
        return super().get_filter_params(default_version_to_head)


class CollectionListView(CollectionBaseView, ConceptDictionaryCreateMixin, ListWithHeadersMixin, RepoListCSVMixin):
    csv_label = 'Collection'
    csv_type_field = 'collection_type'
    serializer_class = CollectionListSerializer
    is_searchable = True
    es_fields = Collection.es_fields
    document_model = CollectionDocument
    facet_class = CollectionFacetedSearch
    default_filters = {'version': HEAD}

    def apply_filters(self, queryset):
        # the retired rule of the search and the facets: retired ones are left out unless includeRetired=true
        return queryset.filter(retired=False) if self._should_exclude_retired_from_search_results() else queryset

    def get_queryset(self):
        return self.filter_queryset_by_public_access(
            self.apply_filters(super().get_queryset()))

    def get_serializer_class(self):
        if self.is_brief():
            return CollectionMinimalSerializer
        if self.request.method == 'GET' and self.is_verbose():
            return CollectionDetailSerializer
        if self.request.method == 'POST':
            return CollectionCreateSerializer

        return CollectionListSerializer

    @swagger_auto_schema(
        manual_parameters=[
            q_param, limit_param, sort_desc_param, sort_asc_param, page_param, verbose_param,
            include_retired_param, updated_since_param, canonical_url_param, all_versions_param,
            include_facets_header, compress_header
        ]
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class CollectionLogoView(CollectionBaseView, BaseLogoView):
    serializer_class = CollectionDetailSerializer

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionary()]

        return [IsAuthenticated(), CanEditConceptDictionary()]


class CollectionRetrieveUpdateDestroyView(
    CollectionBaseView, ConceptDictionaryUpdateMixin, RetrieveAPIView, UpdateAPIView, TaskMixin
):
    serializer_class = CollectionDetailSerializer
    writes_own_object = True  # its DELETE deletes the repository, and its PUT/PATCH can publish it

    def get_object(self, queryset=None):
        instance = self.get_queryset().filter(is_active=True).order_by('-created_at').first()
        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)
        if not get(settings, 'TEST_MODE', False):
            if instance.should_set_active_concepts:
                instance.update_concepts_count()
            if instance.should_set_active_mappings:
                instance.update_mappings_count()
            for version in instance.versions.exclude(id=instance.id):
                if version.should_set_active_concepts:
                    version.update_concepts_count()
                if version.should_set_active_mappings:
                    version.update_mappings_count()

        instance.get_checksums()
        for version in instance.versions:
            version.get_checksums()

        return instance

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionary()]

        return [IsAuthenticated(), CanEditConceptDictionary()]

    def delete(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        collection = self.get_object()
        result = self.perform_task(delete_collection, (collection.id, ))

        if isinstance(result, Response):
            return result

        if result is True:
            return Response({'detail': DELETE_SUCCESS}, status=status.HTTP_204_NO_CONTENT)

        return Response({'detail': get(result, 'messages', [DELETE_FAILURE])}, status=status.HTTP_400_BAD_REQUEST)


def get_reference_or_404(collection, reference_id):
    """
    The collection version's reference with this ID. A reference the version doesn't hold, or an ID no reference can
    have, answers 404: versioned routes take any string, and IDs are ASCII digits only.
    """
    reference_id = str(reference_id)
    reference = collection.references.filter(id=to_int(reference_id, None)).first() if (
        reference_id.isascii() and reference_id.isdigit()) else None
    if not reference:
        raise Http404()

    return reference


class CollectionReferenceView(CollectionBaseView, RetrieveAPIView, DestroyAPIView):
    serializer_class = CollectionReferenceDetailSerializer

    def get_permissions(self):
        if self.request.method == 'DELETE':
            return [IsAuthenticated(), CanEditConceptDictionary()]

        return [CanViewConceptDictionary()]

    def get_object(self, queryset=None):
        collection = super().get_queryset().filter(is_active=True).order_by('-created_at').first()

        if not collection:
            raise Http404()

        if self.request.method == 'DELETE' and not collection.is_head:
            raise Http405()

        self.check_object_permissions(self.request, collection)

        return get_reference_or_404(collection, self.kwargs.get('reference'))

    def destroy(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        reference = self.get_object()
        collection = reference.collection
        collection.remove_references(collection.references.filter(id=reference.id))

        return Response(status=status.HTTP_204_NO_CONTENT)


class CollectionReferenceAbstractResourcesView(CollectionBaseView, ListWithHeadersMixin):
    def get_reference(self):
        """
        The reference in the URL. Its collection version answers 404 when it doesn't exist and 401 or 403 to those who
        can't view it, and a reference that version doesn't hold, or an ID no reference can have, answers 404.
        """
        collection = super().get_queryset().filter(is_active=True).order_by('-created_at').first()

        if not collection:
            raise Http404()

        self.check_object_permissions(self.request, collection)

        return get_reference_or_404(collection, self.kwargs.get('reference'))

    def get_queryset(self):
        return self.get_reference()

    def get(self, request, *args, **kwargs):
        self.get_reference()  # checks the version and reference before a search, its facets or a sort lists from them
        return self.list(request, *args, **kwargs)

    def head(self, request, **kwargs):
        self.get_reference()  # checks the version and reference before a search counts
        return super().head(request, **kwargs)


# Right now only for testing/debugging
class CollectionReferenceResolveView(CollectionReferenceAbstractResourcesView):  # pragma: no cover
    def get_serializer_class(self):
        from core.sources.serializers import SourceVersionListSerializer
        return SourceVersionListSerializer

    def get(self, request, *args, **kwargs):
        reference = self.get_queryset()
        data = reference.get_resolved_repo_versions_serialized(user=request.user)
        return Response(data)


class CollectionReferenceConceptsView(CollectionReferenceAbstractResourcesView):
    is_page_size_capped = True
    is_searchable = True
    document_model = ConceptDocument
    es_fields = Concept.es_fields
    facet_class = ConceptFacetedSearch

    def get_serializer_class(self):
        from core.concepts.serializers import ConceptVersionDetailSerializer, ConceptVersionListSerializer
        return ConceptVersionDetailSerializer if self.is_verbose() else ConceptVersionListSerializer

    def get_queryset(self):
        return self.filter_retired_members(super().get_queryset().concepts)


class CollectionReferenceMappingsView(CollectionReferenceAbstractResourcesView):
    is_page_size_capped = True
    is_searchable = True
    document_model = MappingDocument
    es_fields = Mapping.es_fields
    facet_class = MappingFacetedSearch

    def get_serializer_class(self):
        from core.mappings.serializers import MappingVersionDetailSerializer, MappingVersionListSerializer
        return MappingVersionDetailSerializer if self.is_verbose() else MappingVersionListSerializer

    def get_queryset(self):
        return self.filter_retired_members(super().get_queryset().mappings)


class CollectionReferencesMixin:
    def apply_filters(self, queryset):  # pylint: disable=too-many-branches
        criterion = []
        for key, value in self.request.query_params.dict().items():
            if not value:
                continue
            if key == 'versioning':
                if value == 'unversioned':
                    criterion.append(Q(resource_version__isnull=True, version__isnull=True))
                elif value == 'repository':
                    criterion.append(Q(version__isnull=False))
                elif value == 'resource':
                    criterion.append(Q(resource_version__isnull=False))
            elif key == 'repo_version':
                criterion.append(Q(version__iexact=value))
            elif key == 'cascade':
                if value in ['any', 'true']:
                    criterion.append(Q(cascade__isnull=False) & ~Q(cascade=''))
                elif value in ['false', 'none']:
                    criterion.append(Q(cascade__isnull=True) | Q(cascade=''))
                else:
                    values = [value] if value.lower() == value else [value, value.lower()]
                    if len(values) == 1:
                        criterion.append(Q(cascade=values[0]) | Q(cascade__method=values[0]))
                    else:
                        criterion.append(Q(cascade__in=values) | Q(cascade__method__in=values))
            elif key == 'definition_type':
                if value in ['false', 'none']:
                    criterion.append(Q(transform__isnull=True) | Q(transform=''))
                if value in ['intensional', TRANSFORM_TO_RESOURCE_VERSIONS]:
                    criterion.append(Q(transform=TRANSFORM_TO_RESOURCE_VERSIONS))
                elif value == TRANSFORM_TO_EXTENSIONAL:
                    criterion.append(Q(transform=TRANSFORM_TO_EXTENSIONAL))
            elif key == 'inclusion_type':
                if value == 'include':
                    criterion.append(Q(include=True))
                elif value == 'exclude':
                    criterion.append(Q(include=False))

        if criterion:
            for criteria in criterion:
                queryset = queryset.filter(criteria)

        return queryset


class CollectionReferencesView(
    CollectionBaseView, ConceptDictionaryUpdateMixin, RetrieveAPIView, DestroyAPIView, ListWithHeadersMixin,
    TaskMixin, CollectionReferencesMixin
):
    is_page_size_capped = True

    def get_serializer_class(self):
        if self.is_verbose():
            return CollectionReferenceDetailSerializer
        return CollectionReferenceSerializer

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionary()]

        return [CanEditConceptDictionary()]

    def get_object(self, queryset=None):
        instance = super().get_queryset().filter(is_active=True).order_by('-created_at').first()

        if not instance:
            raise Http404(NO_MATCH)

        self.check_object_permissions(self.request, instance)

        return instance

    def get_queryset(self):
        search_query = self.request.query_params.get('q', '')
        sort = self.request.query_params.get('search_sort', 'ASC')
        sort = '' if sort == 'ASC' else '-'

        instance = self.get_object()
        queryset = instance.references

        if search_query:
            queryset = queryset.filter(expression__icontains=search_query).order_by(sort + 'expression')
        else:
            queryset = queryset.order_by('-id')

        if self.is_verbose():
            queryset = queryset.select_related('created_by')

        return self.apply_filters(queryset)

    def retrieve(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    @swagger_auto_schema(request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'expressions': openapi.Schema(
                type=openapi.TYPE_ARRAY,
                items=openapi.Items(type=openapi.TYPE_STRING),
                uniqueItems=True,
                description='Expressions List from References, or * for ALL'
            )
        }
    ))
    def delete(self, request, *args, **kwargs):
        return super().delete(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        # every field sent is checked, an empty one too, so nothing is deleted unless all of them are valid
        errors = {}
        for field in ('references', 'expressions'):
            value = request.data.get(field, [])
            if value != ALL and not (
                    isinstance(value, list) and all(isinstance(expression, str) for expression in value)):
                errors[field] = [f'a list of expressions, or "{ALL}"']
        reference_ids = request.data.get('ids', [])
        if not isinstance(reference_ids, list) or not all(str(_id).isdecimal() for _id in reference_ids):
            errors['ids'] = ['a list of reference ids']
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        expressions = request.data.get('references') or request.data.get('expressions')
        if not expressions and not reference_ids:
            return Response(status=status.HTTP_400_BAD_REQUEST)

        if self.should_cascade_mappings() and expressions != ALL and expressions:
            expressions += instance.get_cascaded_mapping_uris_from_concept_expressions(expressions)

        if expressions:
            instance.delete_references(expressions)
        if reference_ids:
            instance.remove_references(instance.references.filter(id__in=reference_ids))

        return Response({'message': OK_MESSAGE}, status=status.HTTP_204_NO_CONTENT)

    def get_data(self):
        cascade = get(self.request.data, 'cascade') or self.request.query_params.get('cascade', '').lower()
        transform = self.request.query_params.get('transformReferences', '').lower()
        data = get(self.request.data, 'data')
        if isinstance(data, dict) and all(not data.get(key) for key in data.keys() if key not in ['exclude']):
            raise Http400()
        return data, cascade, transform

    def check_filters(self, data, cascade, transform, collection=None):
        """Before anything is queued: a filter that can't be applied is a 400, never saved to match everything"""
        try:
            errors = Collection.get_reference_filter_errors(data, self.request.user, cascade, transform, collection)
        except Exception:  # pylint: disable=broad-except
            errors = None  # data the parser can't read is answered by adding it, as before
        if errors:
            raise ValidationError(errors)

    def update(self, request, *args, **kwargs):  # pylint: disable=too-many-locals,unused-argument # Fixme: Sny
        collection = self.get_object()
        data, cascade, transform = self.get_data()
        self.check_filters(data, cascade, transform, collection)
        task_args = (self.request.user.id, data, collection.id, cascade, transform)

        result = self.perform_task(add_references, task_args, queue='default')
        if isinstance(result, Response):
            return result
        added_references_ids, errors = result[:2]
        # an older worker's result has no third item
        unresolved_reasons = dict(result[2]) if len(result) > 2 else {}
        if get(errors, 'error') == 'Collection not found':  # async task, collection may be deleted
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)
        if len(result) > 3 and result[3] is not None:  # the capability policy's refusal, kept apart from the errors
            raise WriteRefused(result[3])

        added_references = CollectionReference.objects.filter(
            id__in=added_references_ids) if added_references_ids else []
        pairs = result[4] if len(result) > 4 else []

        added_expressions = set()
        added_original_expressions = set()
        is_deprecated = False
        for reference in added_references:
            added_expressions.add(reference.expression)
            if reference.cascade and reference.transform:
                added_expression = reference.expression or reference.original_expression
            else:
                added_expression = reference.original_expression or reference.expression
            added_original_expressions.add(added_expression)
            if not is_deprecated and reference.resource_version:
                is_deprecated = True
        if errors:
            for expression in errors:
                added_original_expressions.add(expression)

        results = []
        unresolved_items = self.get_unresolved_items(
            collection, added_references, unresolved_reasons, self.request.user)

        results += self.create_pair_items(added_references, pairs, unresolved_items)
        paired = {pair[0] for pair in pairs}
        added_original_expressions -= paired
        added_expressions -= paired  # answered above: never another address's success

        for expression in added_original_expressions:
            response_item = self.create_response_item(added_expressions, errors, expression, unresolved_items)
            if response_item:
                results.append(response_item)

        response = Response(results, status=status.HTTP_200_OK)
        if is_deprecated:
            response[DEPRECATED_API_HEADER] = True
        return response

    def should_cascade_mappings(self):
        return self.request.query_params.get('cascade', '').lower() == SOURCE_MAPPINGS

    @staticmethod
    def get_unresolved_items(collection, references, unresolved_reasons, user):
        """{expression: response item} of the added include references its expansion found nothing for.
        A repository version `user` can't view is left out, so it answers as one that doesn't exist."""
        unresolved_refs = [reference for reference in references if reference.id in unresolved_reasons]
        expansion = collection.expansion if unresolved_refs else None
        if not expansion:
            return {}
        system_version_cache, release_head_cache = {}, {}
        items = {}
        for reference in unresolved_refs:
            reason = unresolved_reasons[reference.id]
            item = {'added': True, 'resolved': False, 'expression': reference.expression}
            release = None if reason == REFERENCE_EXCLUDED_BY_PARAMETERS else reference.get_release_added_after(
                expansion, user, system_version_cache, release_head_cache)
            item['reason'] = UNRESOLVED_NOT_IN_RELEASE if release else UNRESOLVED_REASON_CODES.get(
                reason, UNRESOLVED_NOT_FOUND)
            # one OCL couldn't evaluate, as its requester sees it, isn't one that matched nothing
            if not release and reason == REFERENCE_FOUND_NOTHING and reference.is_repository_not_found_for(
                    expansion, user, system_version_cache):
                item['reason'] = UNRESOLVED_REPOSITORY_NOT_FOUND
            if release:
                item['repo_versions'] = [release.uri]
                item['message'] = REFERENCE_ADDED_AFTER_RELEASE_FMT.format(
                    collection.name, 'mapping' if reference.is_mapping else 'concept', release.uri,
                    drop_version(release.uri), drop_version(release.uri))
            elif reason == REFERENCE_FOUND_NOTHING and item['reason'] == UNRESOLVED_REPOSITORY_NOT_FOUND:
                item['repo_versions'] = [reference.system]
                item['message'] = REFERENCE_REPOSITORY_NOT_FOUND_FMT.format(
                    collection.name, reference.named_repository)
            elif reason == REFERENCE_VERSION_NOT_HELD:
                named_version = reference.resolve_expression_system_version if reference.names_repo_version else None
                named_version = named_version if named_version and named_version.has_view_access(user) else None
                item['repo_versions'] = [named_version.uri if named_version else reference.system]
                message_format = REFERENCE_NAMED_VERSION_NOT_HELD_FMT if named_version else \
                    REFERENCE_VERSION_NOT_HELD_FMT
                item['message'] = message_format.format(
                    collection.name, item['repo_versions'][0], reference.resource_version)
            elif reason == REFERENCE_FILTER_NOT_APPLIED:
                item['repo_versions'] = []
                item['message'] = REFERENCE_FILTER_NOT_APPLIED_FMT.format(collection.name, ', '.join(
                    f"property '{entry['property']}' op '{entry['op']}'" for entry in reference.unapplied_filters))
            elif reason in (REFERENCE_VALUESET_NOT_FOUND, REFERENCE_VALUESET_NOT_EXPANDED, REFERENCE_VALUESET_LOOP):
                item['repo_versions'] = [
                    valueset for valueset, _reason in reference.unapplied_valuesets if _reason == reason
                ] or list(reference.valueset or [])
                message_format = {
                    REFERENCE_VALUESET_NOT_FOUND: REFERENCE_VALUESET_NOT_FOUND_FMT,
                    REFERENCE_VALUESET_LOOP: REFERENCE_VALUESET_LOOP_FMT,
                }.get(reason, REFERENCE_VALUESET_NOT_EXPANDED_FMT)
                item['message'] = message_format.format(collection.name, ', '.join(item['repo_versions']))
            else:
                item['repo_versions'] = reference.get_evaluated_repo_version_urls(
                    expansion, user, system_version_cache)
                message_format = REFERENCE_EXCLUDED_BY_PARAMETERS_FMT if reason == REFERENCE_EXCLUDED_BY_PARAMETERS \
                    else REFERENCE_RESOLVED_TO_NOTHING_FMT
                item['message'] = message_format.format(
                    collection.name, ', '.join(item['repo_versions']) or 'any repository version')
            items[reference.expression] = item
        return items

    def create_pair_items(self, added_references, pairs, unresolved_items):
        """An item for the inclusion and one for the exclusion of each address a request held both of, marked by
        `exclude`"""
        items = []
        for expression, include_error, exclude_error in pairs:
            for include, error in ((True, include_error), (False, exclude_error)):
                if error:
                    item = self.create_error_message({expression: error}, expression)
                elif any(ref.expression == expression and ref.include == include for ref in added_references):
                    item = self.create_success_message(
                        {expression}, expression, unresolved_items if include else {})
                else:
                    continue
                items.append({**item, 'exclude': not include})
        return items

    def create_response_item(self, added_expressions, errors, expression, unresolved_items):
        adding_expression_failed = len(errors) > 0 and expression in errors
        if adding_expression_failed:
            return self.create_error_message(errors, expression)
        return self.create_success_message(added_expressions, expression, unresolved_items)

    def create_success_message(self, added_expressions, expression, unresolved_items):
        references = [expression] if expression in added_expressions else list(
            filter(lambda expr: expr.startswith(expression), added_expressions))
        if len(references) < 1:
            return None

        if references[0] in unresolved_items:
            return unresolved_items[references[0]]

        return {
            'added': True,
            'expression': references[0],
            'message': self.select_update_message(expression)
        }

    @staticmethod
    def create_error_message(errors, expression):
        error_message = errors.get(expression, {})
        return {
            'added': False,
            'expression': expression,
            'message': error_message
        }

    def select_update_message(self, expression):
        expression_parts = expression.split('/')
        resource_type = get(expression_parts, '5')

        if is_version_specified(expression):
            return self.resource_version_added_message_by_type(resource_type, self.parent_resource.name)

        resource_name = get(expression_parts, '6')
        return self.resource_added_message_by_type(resource_name, self.parent_resource.name, resource_type)

    @staticmethod
    def resource_version_added_message_by_type(resource_type, collection_name):
        if resource_type == 'concepts':
            return CONCEPT_VERSION_ADDED_TO_COLLECTION
        if resource_type == 'mappings':
            return MAPPING_VERSION_ADDED_TO_COLLECTION
        return UNKNOWN_REFERENCE_ADDED_TO_COLLECTION_FMT.format(collection_name)

    @staticmethod
    def resource_added_message_by_type(resource_name, collection_name, resource_type):
        if resource_type == 'concepts':
            return CONCEPT_ADDED_TO_COLLECTION_FMT.format(resource_name, collection_name)
        if resource_type == 'mappings':
            return MAPPING_ADDED_TO_COLLECTION_FMT.format(resource_name, collection_name)
        return UNKNOWN_REFERENCE_ADDED_TO_COLLECTION_FMT.format(collection_name)


class CollectionReferencesPreview(CollectionBaseView):
    writes_content = False  # evaluates references without adding them

    def get_permissions(self):
        # evaluating arbitrary expressions (with cascade) is expensive: collection editors only (ocl_online#230)
        return [CanEditConceptDictionary()]

    def get_serializer_class(self):
        if self.is_verbose():
            return CollectionReferenceDetailSerializer
        return CollectionReferenceSerializer

    def get_data(self):
        cascade = get(self.request.data, 'cascade') or self.request.query_params.get('cascade', '').lower()
        transform = self.request.query_params.get('transformReferences', '').lower()
        data = get(self.request.data, 'data')
        if isinstance(data, dict) and all(not data.get(key) for key in data.keys() if key not in ['exclude']):
            raise Http400()
        return data, cascade, transform

    def generate_references(self, collection):
        data, cascade, transform = self.get_data()
        generated = []
        for reference in collection.parse_expressions(
                data, self.request.user, cascade, transform, collection=collection):
            reference.expression = reference.build_expression()
            generated += reference.generate_references()
        return generated

    def get_preview(self):
        from core.concepts.serializers import ConceptListSerializer
        from core.mappings.serializers import MappingListSerializer

        collection = self.get_object()
        label_context = {'user': self.request.user}  # whose source versions the concepts and mappings name
        results = []
        # as add_references saves them: one reference for each address and direction, the last of them
        for ref in CollectionReference.dedupe_by_expression(self.generate_references(collection)):
            ref.collection = collection
            ref.evaluate()
            concepts = ref._concepts  # pylint: disable=protected-access
            mappings = ref._mappings  # pylint: disable=protected-access
            has_concepts = concepts.exists() if concepts is not None else False
            has_mappings = mappings.exists() if mappings is not None else False
            results.append(
                {
                    'reference': ref.expression,
                    'concepts': ConceptListSerializer(
                        concepts.order_by('mnemonic')[:25], many=True, context=label_context
                    ).data if has_concepts else [],
                    'mappings': MappingListSerializer(
                        mappings.order_by('mnemonic')[:25], many=True, context=label_context
                    ).data if has_mappings else [],
                    'concepts_count': concepts.count() if has_concepts else 0,
                    'mappings_count': mappings.count() if has_mappings else 0,
                    'exclude': not ref.include
                }
            )
        return Response(results)

    def post(self, request, **kwargs):  # pylint: disable=unused-argument
        return self.get_preview()


class CollectionReferenceConversionsBaseView(CollectionBaseView):
    """HEAD only: a released collection version's references are never converted"""
    def get_permissions(self):
        # evaluates many references, and only the collection's editors can convert them
        return [CanEditConceptDictionary()]

    def get_object(self, queryset=None):
        instance = self.get_queryset().filter(version=HEAD, is_active=True).first()
        if not instance:
            raise Http404(NO_MATCH)
        self.check_object_permissions(self.request, instance)
        return instance


class CollectionReferenceConversionsPreviewView(CollectionReferenceConversionsBaseView):
    writes_content = False  # reports what converting would bring in, changes nothing

    @swagger_auto_schema(request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'ids': openapi.Schema(
                type=openapi.TYPE_ARRAY, items=openapi.Items(type=openapi.TYPE_INTEGER),
                description=f'Reference ids, at most {MAX_REFERENCES}, or "*" for every resource-versioned reference'),
            'offset': openapi.Schema(
                type=openapi.TYPE_INTEGER, description=f'With "*": where to start; {MAX_REFERENCES} per page'),
        }
    ))
    def post(self, request, **kwargs):  # pylint: disable=unused-argument
        collection = self.get_object()
        ids = request.data.get('ids')
        try:
            offset = max(int(request.data.get('offset') or 0), 0)
        except (TypeError, ValueError):
            return Response({'offset': ['must be a number']}, status=status.HTTP_400_BAD_REQUEST)
        if ids == ALL:
            candidates = ReferenceConversions.get_candidates(collection)
            total = candidates.count()
            references = list(candidates[offset:offset + MAX_REFERENCES])
        elif isinstance(ids, list) and ids and len(ids) <= MAX_REFERENCES:
            references = list(collection.references.filter(id__in=ids).order_by('id'))
            total, offset = len(references), 0
        else:
            return Response(
                {'ids': [f'a list of at most {MAX_REFERENCES} reference ids, or "*"']},
                status=status.HTTP_400_BAD_REQUEST)
        data = ReferenceConversions(collection, request.user).preview(references)
        following = offset + len(references)
        data['summary'].update(total=total, offset=offset, next_offset=following if following < total else None)
        return Response(data)


class CollectionReferenceConversionsView(CollectionReferenceConversionsBaseView, TaskMixin):
    @swagger_auto_schema(request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'conversions': openapi.Schema(
                type=openapi.TYPE_ARRAY, items=openapi.Items(type=openapi.TYPE_OBJECT),
                description=f'[{{"id": reference id, "to": one of {", ".join(CONVERSIONS)}, "repo_version": optional, '
                            'the version the preview showed; a conversion that now resolves elsewhere isn\'t made}]'),
            'all': openapi.Schema(
                type=openapi.TYPE_STRING, description='Instead of conversions: convert every resource-versioned '
                                                      f'reference to this, one of {", ".join(CONVERSIONS)}'),
        }
    ))
    def post(self, request, **kwargs):  # pylint: disable=unused-argument
        collection = self.get_object()
        conversions = self.get_conversions(collection)
        if conversions is None:
            return Response(
                {'conversions': [f'a list of {{"id", "to"}} with "to" one of {", ".join(CONVERSIONS)}, or "all"']},
                status=status.HTTP_400_BAD_REQUEST)
        result = self.perform_task(convert_references, (request.user.id, collection.id, conversions), queue='default')
        if isinstance(result, Response):
            return result
        if result.get('error'):
            return Response(result, status=status.HTTP_400_BAD_REQUEST)
        if result.get('refusal') is not None:
            raise WriteRefused(result['refusal'])
        return Response(result['results'])

    def get_conversions(self, collection):
        to_all = self.request.data.get('all')
        if to_all:
            if to_all not in CONVERSIONS:
                return None
            return [
                {'id': reference_id, 'to': to_all}
                for reference_id in ReferenceConversions.get_candidates(collection).values_list('id', flat=True)]
        conversions = self.request.data.get('conversions')
        if not isinstance(conversions, list) or not conversions:
            return None
        if not all(
                isinstance(item, dict) and isinstance(item.get('id'), int) and item.get('to') in CONVERSIONS and
                isinstance(item.get('repo_version') or '', str)
                for item in conversions):
            return None
        # repo_version, optional: the version the preview showed, so a change since then is refused
        return [
            {'id': item['id'], 'to': item['to'], **({'repo_version': item['repo_version']} if item.get(
                'repo_version') else {})}
            for item in conversions]


class CollectionVersionReferencesView(CollectionVersionBaseView, ListWithHeadersMixin, CollectionReferencesMixin):
    is_page_size_capped = True

    def get_serializer_class(self):
        if self.is_verbose():
            return CollectionReferenceDetailSerializer
        return CollectionReferenceSerializer

    def get_references(self):
        """
        The references GET lists: the collection version's, matching `q` and the filters. The version answers 404 when
        it doesn't exist and 401 or 403 to those who can't view it.
        """
        object_version = self.get_queryset().first()
        if not object_version:
            raise Http404()
        self.check_object_permissions(self.request, object_version)
        references = object_version.references.filter(expression__icontains=self.request.query_params.get('q', ''))
        return self.apply_filters(references)

    def get(self, request, *args, **kwargs):
        references = self.get_references()
        sort = self.request.query_params.get('search_sort', 'ASC')
        self.object_list = references if sort == 'ASC' else list(reversed(references))
        return self.list(request, *args, **kwargs)

    def head(self, request, **kwargs):  # pylint: disable=unused-argument
        response = Response()
        response['num_found'] = self.get_references().count()
        return response


class CollectionVersionListView(
        RepoVersionListMixin, CollectionVersionBaseView, CreateAPIView, ListWithHeadersMixin
):
    released_filter = None
    processing_filter = None
    default_qs_sort_attr = '-created_at'

    def get_permissions(self):
        """Listing versions needs view access to the collection. Creating one needs staff, the owner or a member."""
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionary(), ]

        return [IsAuthenticated(), CanEditConceptDictionaryVersion()]

    def get_serializer_class(self):
        if self.request.method in ['GET', 'HEAD'] and self.is_verbose():
            return CollectionVersionDetailSerializer
        if self.request.method == 'POST':
            return CollectionCreateSerializer
        if self.is_brief():
            return CollectionVersionMinimalSerializer

        return CollectionVersionListSerializer

    def get(self, request, *args, **kwargs):
        self.check_repos_permissions()  # before `released`, so it answers for every repository the URL names
        self.released_filter = parse_boolean_query_param(request, RELEASED_PARAM, self.released_filter)
        self.processing_filter = parse_boolean_query_param(request, PROCESSING_PARAM, self.processing_filter)
        return self.list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        head_object = self.get_head()
        if not head_object:
            raise Http404()
        version = request.data.pop('id', None)
        payload = {
            "name": head_object.name, **request.data,
            # the version is the URL's repository's, whatever the body says
            "mnemonic": head_object.mnemonic, "id": head_object.mnemonic,
            "organization_id": head_object.organization_id, "user_id": head_object.user_id,
            'version': version
        }
        serializer = self.get_serializer(data=payload)
        if serializer.is_valid():
            try:
                instance = serializer.create_version(payload)
                if serializer.is_valid():
                    serializer = CollectionDetailSerializer(instance, context={'request': request})
                    return Response(serializer.data, status=status.HTTP_201_CREATED)
            except IntegrityError as ex:
                return Response(
                    {
                        'error': str(ex),
                        'detail': VERSION_ALREADY_EXISTS.format(version)
                    },
                    status=status.HTTP_409_CONFLICT
                )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.released_filter is not None:
            queryset = queryset.filter(released=self.released_filter)
        if not self.request.query_params.get('csv'):  # djqscsv can't write values() that carry annotations
            queryset = Collection.annotate_expansion_health(queryset)
        return queryset.order_by('-created_at')


class CollectionLatestVersionRetrieveUpdateView(
        RepoLatestVersionMixin, CollectionVersionBaseView, RetrieveAPIView, UpdateAPIView):
    serializer_class = CollectionVersionDetailSerializer
    writes_own_object = True  # its PUT/PATCH can publish the version it resolves to

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionaryVersion(), ]

        return [IsAuthenticated(), CanEditConceptDictionaryVersion()]

    def update(self, request, *args, **kwargs):
        self.object = self.get_object()
        head = self.object.head
        if not head:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        serializer = self.get_serializer(self.object, data=request.data, partial=True)

        if serializer.is_valid():
            self.object = serializer.save(force_update=True)
            if serializer.is_valid():
                serializer = CollectionVersionDetailSerializer(self.object, context={'request': request})
                return Response(serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CollectionVersionRetrieveUpdateDestroyView(CollectionBaseView, RetrieveAPIView, UpdateAPIView, TaskMixin):
    serializer_class = CollectionVersionDetailSerializer
    writes_own_object = True  # its PUT/PATCH can publish the version, and on HEAD/ its DELETE deletes the repository

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionaryVersion()]
        return [CanEditConceptDictionaryVersion()]

    def get_object(self, queryset=None):
        instance = get_object_or_404(self.get_queryset())
        self.check_object_permissions(self.request, instance)
        if not get(settings, 'TEST_MODE', False):
            if instance.should_set_active_concepts:
                instance.update_concepts_count()
            if instance.should_set_active_mappings:
                instance.update_mappings_count()
        return instance

    def update(self, request, *args, **kwargs):
        self.object = self.get_object()
        was_released = self.object.released
        head = self.object.head
        if not head:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        serializer = self.get_serializer(self.object, data=request.data, partial=True)

        if serializer.is_valid():
            # its default expansion: the one it has, or is given here ('' for none)
            expansion_uri = serializer.validated_data.get('expansion_uri', self.object.expansion_uri) or ''
            waits_for = self.object.release_waits_for_expansion(expansion_uri) if \
                serializer.validated_data.get('released') and not was_released else None
            if waits_for:
                return Response({'detail': waits_for}, status=status.HTTP_409_CONFLICT)
            had_default = self.object.expansion_uri
            self.object = serializer.save(force_update=True)
            if serializer.is_valid():
                if self.object.expansion_uri != had_default:
                    self.object.forget_changelog()
                if self.object.released and not was_released:
                    from core.events.models import Event
                    self.object.record_event(Event.RELEASED)
                return Response(serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, _, **kwargs):  # pylint: disable=unused-argument
        result = self.perform_task(delete_collection, (self.get_object().id,))

        if isinstance(result, Response):
            return result

        if result is True:
            return Response({'detail': DELETE_SUCCESS}, status=status.HTTP_204_NO_CONTENT)

        return Response({'detail': get(result, 'messages', [DELETE_FAILURE])}, status=status.HTTP_400_BAD_REQUEST)


class ExpansionsCSVMixin:
    # fields the API doesn't show, so the CSV doesn't list them either
    CSV_LEFT_OUT = ('supplements_used', 'reserved_codes')

    @classmethod
    def get_csv_columns(cls):
        """{field attname: its column}, as a values() export named them: a field's verbose name, an FK's attname; but
        those the API doesn't show (CSV_LEFT_OUT)"""
        return {
            field.attname: field.verbose_name if field.attname == field.name else field.attname
            for field in Expansion._meta.concrete_fields  # pylint: disable=protected-access
            if field.name not in cls.CSV_LEFT_OUT}

    def get_csv_headers(self):
        return list(self.get_csv_columns().values())

    def get_csv_rows(self, queryset):
        """A row of its columns per expansion, read once, with the parameters and unresolved versions the reader may
        see, as the JSON has them"""
        access = ValueSetViewAccess(self.request.user)
        columns = self.get_csv_columns()
        rows = []
        for expansion in queryset.select_related('collection_version'):
            row = {column: getattr(expansion, attname) for attname, column in columns.items()}
            row[columns['parameters']] = expansion.get_parameters_for(access)
            row[columns['unresolved_repo_versions']] = expansion.get_unresolved_repo_versions_for(access.user)
            rows.append(row)
        return rows

    def get_csv_field_serializers(self):
        access = ValueSetViewAccess(self.request.user)
        columns = self.get_csv_columns()
        return {columns['health']: lambda value: str(get_health_for(value, access)),
                columns['deleted_locked_repo_versions']: lambda value: str(get_deleted_locks_for(value, access))}


class CollectionVersionExpansionsView(ExpansionsCSVMixin, CollectionBaseView, ListWithHeadersMixin, CreateAPIView):
    sync = False

    def get_serializer_class(self):
        if self.is_verbose():
            return ExpansionDetailSerializer
        return ExpansionSerializer

    def get_response_serializer_class(self):
        return ExpansionSerializer

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionaryVersion()]
        # a new expansion changes what the version resolves to: an edit of it
        return [CanEditConceptDictionaryVersion()]

    def get_queryset(self):
        instance = get_object_or_404(super().get_queryset())
        self.check_object_permissions(self.request, instance)
        return instance.expansions.all()

    def get_object(self, queryset=None):
        instance = get_object_or_404(self.get_base_queryset())
        self.check_object_permissions(self.request, instance)
        return instance

    @swagger_auto_schema(
        manual_parameters=[verbose_param, include_summary_param, page_param, limit_param]
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        version = self.get_object()
        if version.is_seeding_references:  # built now, it would hold none of the references still to be copied
            raise Http409(VERSION_SEED_PENDING)
        try:
            expansion = version.cascade_children_to_expansion(
                expansion_data=serializer.get_expansion_data(version, request.user), index=True, sync=self.sync)
        except DjangoValidationError as ex:
            return Response(ex.message_dict, status=status.HTTP_400_BAD_REQUEST)
        headers = self.get_success_headers(serializer.validated_data)
        return Response(
            self.get_response_serializer_class()(expansion, context={'request': request}).data,
            status=status.HTTP_201_CREATED, headers=headers)


class CollectionExpansionsView(ExpansionsCSVMixin, CollectionBaseView, ListWithHeadersMixin):
    """List the expansions across the versions of a collection the requester can view."""

    def get_serializer_class(self):
        if self.is_verbose():
            return ExpansionDetailSerializer
        return ExpansionSerializer

    def get_queryset(self):
        instance = get_object_or_404(super().get_queryset())
        self.check_object_permissions(self.request, instance)
        # viewing HEAD doesn't make a private release's expansions visible: only versions the requester can view
        versions = instance.versions
        viewable = Collection.get_viewable_versions_criteria(self.request.user)
        if viewable is not None:
            versions = versions.filter(viewable)
        return Expansion.objects.filter(collection_version_id__in=versions.values('id'))

    @swagger_auto_schema(
        manual_parameters=[verbose_param, include_summary_param, page_param, limit_param]
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class CollectionVersionExpansionBaseView(CollectionBaseView):
    serializer_class = ExpansionSerializer

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionaryVersion()]
        # deleting or re-evaluating an expansion changes what the version resolves to: an edit of it
        return [CanEditConceptDictionaryVersion()]

    def get_object(self, queryset=None):
        expansion = self.get_queryset().first()
        if not expansion:
            raise Http404()

        return expansion

    def get_queryset(self):
        version = get_object_or_404(super().get_queryset())
        self.check_object_permissions(self.request, version)
        self.request.instance = version
        return version.expansions.filter(mnemonic=self.kwargs.get('expansion'))

    def destroy(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        """Every DELETE of an expansion leaves its version's default expansion in place."""
        expansion = self.get_object()
        if expansion.is_default:
            return Response({'errors': ['Cannot delete default expansion']}, status=status.HTTP_400_BAD_REQUEST)
        self.perform_destroy(expansion)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CollectionVersionExpansionView(CollectionVersionExpansionBaseView, RetrieveAPIView, DestroyAPIView):
    serializer_class = ExpansionDetailSerializer
    permission_classes = (CanViewConceptDictionary, )


class CollectionVersionExpansionResolvedRepoUpdatesView(
    CollectionVersionExpansionBaseView, RetrieveAPIView, DestroyAPIView):
    serializer_class = ExpansionDetailSerializer
    permission_classes = (HasAccessToVersionedObject, )

    def perform_destroy(self, instance):
        instance.soft_delete()

    def get(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        obj = self.get_object()
        return Response(
            obj.get_resolved_repo_version_diff_with_latest_updates(ValueSetViewAccess(request.user)),
            status=status.HTTP_200_OK)


class CollectionVersionExpansionReEvaluateView(CollectionVersionExpansionBaseView, TaskMixin):
    serializer_class = TaskSerializer

    def post(self, request, **kwargs):  # pylint: disable=unused-argument
        obj = self.get_object()

        # marked in one update, so of two requests only one goes on, and only it can take the mark off
        expansions = Expansion.objects.filter(id=obj.id)
        if obj.is_processing or not expansions.filter(is_processing=False).update(
                is_processing=True, build_queued_at=None, updated_at=timezone.now()):
            return Response({'detail': 'Expansion is already being processed'}, status=status.HTTP_409_CONFLICT)
        obj.is_processing = True
        # an export being written would list members from before and after, and be uploaded after the clean-up. Marked
        # first, and the version read after: an export marks itself before it waits for the expansion, so one of the
        # two sees the other
        try:
            version = Collection.objects.get(id=obj.collection_version_id)
            exporting = version.expansion_uri == obj.uri and version.is_exporting
        except Exception:
            expansions.update(is_processing=False)
            raise
        if exporting:
            expansions.update(is_processing=False)
            return Response({'detail': 'Collection version is being exported'}, status=status.HTTP_409_CONFLICT)

        # its args name the expansion, so a check for a build of it still to run finds this one
        result = self.perform_task(
            seed_children_to_expansion, (obj.id, True, True), queue='indexing', persist_args=True)

        if isinstance(result, Response):
            return result

        return Response(status=status.HTTP_204_NO_CONTENT)


class CollectionVersionExpansionChildrenView(CollectionVersionExpansionBaseView, ListWithHeadersMixin):
    health_resource_type = None

    def get_queryset(self):
        expansion = super().get_queryset().first()

        if not expansion:
            raise Http404()

        self.expansion = expansion  # pylint: disable=attribute-defined-outside-init
        return expansion

    def serialize_list(self, results, paginator=None):
        data = super().serialize_list(results, paginator)
        if self.request.query_params.get(INCLUDE_HEALTH) in get_truthy_values() and Expansion.is_health_on():
            self.add_member_health(results, data['results'] if isinstance(data, dict) else data)
        return data

    def add_member_health(self, members, items):
        """Each member of this page gets its class and the references that judged it, computed for this page"""
        from core.collections.health import ExpansionHealth
        members = list(members)
        classes = ExpansionHealth(self.expansion).classify(self.health_resource_type, [member.id for member in members])
        references_uri = f'{self.expansion.collection_version.uri}references/'
        for member, item in zip(members, items):
            # by the row's own id where it has one; the serializer keeps the page's order, so position matches too
            member_id = int(item['uuid']) if item.get('uuid') else member.id
            member_class, reference_ids, _ = classes.get(member_id, (None, [], False))
            item['health'] = {
                'class': member_class,
                'references': [f'{references_uri}{reference_id}/' for reference_id in reference_ids]
            }

    @swagger_auto_schema(manual_parameters=[include_health_param])
    def get(self, request, *args, **kwargs):
        self.get_queryset()
        return self.list(request, *args, **kwargs)

    def head(self, request, **kwargs):
        self.get_queryset()  # checks the version and expansion before a search counts them
        return super().head(request, **kwargs)


class CollectionVersionExpansionConceptsView(CollectionVersionExpansionChildrenView):
    is_page_size_capped = True
    is_searchable = True
    document_model = ConceptDocument
    es_fields = Concept.es_fields
    facet_class = ConceptFacetedSearch
    default_qs_sort_attr = '-id'

    health_resource_type = 'concepts'

    def get_serializer_class(self):
        from core.concepts.serializers import ConceptDetailSerializer, ConceptListSerializer
        return ConceptDetailSerializer if self.is_verbose() else ConceptListSerializer

    def get_queryset(self):
        return self.filter_retired_members(super().get_queryset().concepts.filter())


class CollectionVersionExpansionMappingsView(CollectionVersionExpansionChildrenView):
    is_page_size_capped = True
    is_searchable = True
    document_model = MappingDocument
    es_fields = Mapping.es_fields
    facet_class = MappingFacetedSearch
    default_qs_sort_attr = '-id'

    health_resource_type = 'mappings'

    def get_serializer_class(self):
        from core.mappings.serializers import MappingDetailSerializer, MappingListSerializer
        return MappingDetailSerializer if self.is_verbose() else MappingListSerializer

    def get_queryset(self):
        return self.filter_retired_members(super().get_queryset().mappings.filter())


class ExpansionResourcesIndexView(CollectionVersionExpansionBaseView, IndexingTaskMixin):
    serializer_class = TaskBriefSerializer
    permission_classes = (IsAdminUser, )
    resource = None

    def get_task_function(self):
        return index_expansion_concepts if self.resource == 'concepts' else index_expansion_mappings

    def get_task_args(self, instance):
        return (instance.id,)


class ExpansionConceptsIndexView(ExpansionResourcesIndexView):
    resource = 'concepts'


class ExpansionMappingsIndexView(ExpansionResourcesIndexView):
    resource = 'mappings'


class CollectionVersionConceptsView(CollectionBaseView, ListWithHeadersMixin):
    is_page_size_capped = True
    is_searchable = True
    document_model = ConceptDocument
    es_fields = Concept.es_fields
    facet_class = ConceptFacetedSearch
    default_qs_sort_attr = '-id'

    def get_object(self, queryset=None):
        instance = get_object_or_404(self.get_base_queryset())
        self.check_object_permissions(self.request, instance)
        self.request.instance = instance
        return instance.expansion

    def get_serializer_class(self):
        return Concept.get_serializer_class(verbose=self.is_verbose(), version=True, brief=self.is_brief())

    def get_queryset(self):
        expansion = self.get_object()
        queryset = Concept.objects.none()
        if expansion:
            queryset = self.filter_retired_members(expansion.concepts.filter())

        return queryset

    def get(self, request, *args, **kwargs):
        self.get_object()  # to set instance on request for references
        return self.list(request, *args, **kwargs)

    def head(self, request, **kwargs):
        self.get_object()  # checks the version before a search counts its expansion
        return super().head(request, **kwargs)


class CollectionVersionResourceRetrieveView(CollectionBaseView):
    _expansion = None

    def get_expansion(self):
        """The expansion the URL names, else the version's default one: looked up and checked once per request"""
        if self._expansion is None:
            self._expansion = self.find_expansion()
        return self._expansion

    def find_expansion(self):
        instance = get_object_or_404(self.get_base_queryset())
        self.check_object_permissions(self.request, instance)
        if 'expansion' in self.kwargs:
            expansion = instance.expansions.filter(mnemonic=self.kwargs['expansion']).first()
        else:
            expansion = instance.expansion

        if not expansion:
            raise Http404()
        self.request.instance = instance
        return expansion

    def get_object(self, queryset=None):
        return self.apply_filters(self.get_queryset()).first()

    def apply_filters(self, queryset=None):
        uri_param = self.request.query_params.dict().get('uri')
        if uri_param:
            queryset = queryset.filter(**Concept.get_parent_and_owner_filters_from_uri(uri_param))
        count = queryset.count()
        if count == 0:
            raise Http404()
        if count > 1 and not uri_param:
            raise Http409()
        return queryset


class CollectionVersionConceptRetrieveView(CollectionVersionResourceRetrieveView, RetrieveAPIView):
    def get_queryset(self):
        expansion = self.get_expansion()
        concepts = expansion.concepts.filter(mnemonic=self.kwargs['concept'])
        if 'concept_version' in self.kwargs:
            concepts = concepts.filter(version=self.kwargs['concept_version'])
        return concepts

    def get_serializer_class(self):
        from core.concepts.serializers import ConceptVersionDetailSerializer
        return ConceptVersionDetailSerializer


class CollectionVersionConceptCascadeView(ConceptCascadeView, CollectionVersionConceptRetrieveView):
    def get_queryset(self):
        """The version's, or HEAD's when none is named: any of its expansions', unless the URL names one."""
        if 'expansion' in self.kwargs:
            expansions = [self.get_expansion()]
        else:
            version = get_object_or_404(self.get_base_queryset())
            if not version.has_view_access(self.request.user):
                raise Http404()  # as set_cascade_repo answers
            expansions = version.expansions.all()
        return Collection.get_expansions_concepts_queryset(expansions, self.params)

    def get_object(self, queryset=None):
        return CollectionVersionConceptRetrieveView.get_object(self, queryset)

    def get_cascade_expansion(self):
        """The expansion the URL names (404 when the version has none of that name); else None, its default one."""
        return self.get_expansion() if 'expansion' in self.kwargs else None


class CollectionVersionConceptMappingsView(CollectionVersionConceptRetrieveView, ListWithHeadersMixin):
    is_page_size_capped = True

    def get_queryset(self):
        queryset = self.apply_filters(super().get_queryset())
        expansion = self.get_expansion()

        concept = queryset.first()

        include_retired = self.request.query_params.get(INCLUDE_RETIRED_PARAM) in get_truthy_values()
        include_indirect_mappings = self.request.query_params.get(INCLUDE_INVERSE_MAPPINGS_PARAM, 'false') == 'true'

        mappings_queryset = expansion.get_mappings_for_concept(
            concept=concept, include_indirect=include_indirect_mappings)
        if not include_retired:
            mappings_queryset = mappings_queryset.exclude(retired=True)

        return mappings_queryset

    def get_serializer_class(self):
        return Mapping.get_serializer_class(verbose=self.is_verbose(), version=True, brief=self.is_brief())

    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class CollectionVersionMappingsView(CollectionBaseView, ListWithHeadersMixin):
    is_page_size_capped = True
    is_searchable = True
    document_model = MappingDocument
    es_fields = Mapping.es_fields
    facet_class = MappingFacetedSearch
    default_qs_sort_attr = '-id'

    def get_object(self, queryset=None):
        instance = get_object_or_404(self.get_base_queryset())
        self.check_object_permissions(self.request, instance)
        self.request.instance = instance
        return instance.expansion

    def get_serializer_class(self):
        return Mapping.get_serializer_class(verbose=self.is_verbose(), version=True, brief=self.is_brief())

    def get_queryset(self):
        expansion = self.get_object()
        queryset = Mapping.objects.none()

        if expansion:
            queryset = self.filter_retired_members(expansion.mappings.filter())

        return queryset

    def get(self, request, *args, **kwargs):
        self.get_object()  # to set instance on request for references
        return self.list(request, *args, **kwargs)

    def head(self, request, **kwargs):
        self.get_object()  # checks the version before a search counts its expansion
        return super().head(request, **kwargs)


class CollectionVersionMappingRetrieveView(CollectionVersionResourceRetrieveView, RetrieveAPIView):
    def get_queryset(self):
        expansion = self.get_expansion()
        mappings = expansion.mappings.filter(mnemonic=self.kwargs['mapping'])
        if 'mapping_version' in self.kwargs:
            mappings = mappings.filter(version=self.kwargs['mapping_version'])
        return mappings

    def get_serializer_class(self):
        from core.mappings.serializers import MappingVersionDetailSerializer
        return MappingVersionDetailSerializer


class CollectionExtrasBaseView(CollectionBaseView):
    def get_permissions(self):
        """Reads need view access to the collection. Writes need staff or edit access."""
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionary(), ]

        return [IsAuthenticated(), CanEditConceptDictionary()]

    def get_object(self, queryset=None):
        instance = get_object_or_404(self.get_queryset(), version=HEAD)
        self.check_object_permissions(self.request, instance)
        return instance


class CollectionExtrasView(CollectionExtrasBaseView, ListAPIView):
    serializer_class = CollectionDetailSerializer

    def list(self, request, *args, **kwargs):
        return Response(get(self.get_object(), 'extras', {}))


class CollectionVersionExtrasView(CollectionBaseView, ListAPIView):
    serializer_class = CollectionDetailSerializer

    def list(self, request, *args, **kwargs):
        instance = get_object_or_404(self.get_queryset(), version=self.kwargs['version'])
        self.check_object_permissions(request, instance)
        return Response(get(instance, 'extras', {}))


class CollectionExtraRetrieveUpdateDestroyView(CollectionExtrasBaseView,
                                               ConceptContainerExtraRetrieveUpdateDestroyView):
    serializer_class = CollectionDetailSerializer


class CollectionVersionProcessingView(ConceptContainerProcessingMixin, CollectionBaseView):
    serializer_class = CollectionVersionDetailSerializer
    resource = 'collection'


class CollectionVersionExportView(ConceptContainerExportMixin, CollectionVersionBaseView):
    entity = 'Collection'
    permission_classes = (CanViewConceptDictionary, IsAuthenticated)
    serializer_class = CollectionVersionExportSerializer


class CollectionVersionExternalExportView(RepoExternalExportMixin, CollectionVersionBaseView):
    serializer_class = RepoExternalExportSerializer


class CollectionSummaryView(SummaryMixin, CollectionBaseView, RetrieveAPIView):
    serializer_class = CollectionSummaryDetailSerializer
    permission_classes = (CanViewConceptDictionary,)

    def get_serializer_class(self):
        if self.is_verbose():
            if self.request.query_params.get('distribution'):
                return CollectionSummaryFieldDistributionSerializer
            return CollectionSummaryVerboseSerializer
        return CollectionSummaryDetailSerializer


class CollectionVersionSummaryView(SummaryMixin, CollectionBaseView, RetrieveAPIView):
    serializer_class = CollectionVersionSummaryDetailSerializer
    permission_classes = (CanViewConceptDictionary,)

    def get_serializer_class(self):
        if self.is_verbose():
            if self.request.query_params.get('distribution'):
                return CollectionVersionSummaryFieldDistributionSerializer
            return CollectionVersionSummaryVerboseSerializer
        return CollectionVersionSummaryDetailSerializer


class CollectionLatestVersionSummaryView(
        RepoLatestVersionMixin, CollectionVersionBaseView, RetrieveAPIView):
    serializer_class = CollectionVersionSummaryDetailSerializer
    permission_classes = (CanViewConceptDictionary,)

    def get_serializer_class(self):
        if self.is_verbose():
            if self.request.query_params.get('distribution'):
                return CollectionVersionSummaryFieldDistributionSerializer
            return CollectionVersionSummaryVerboseSerializer
        return CollectionVersionSummaryDetailSerializer


class CollectionClientConfigsView(CollectionBaseView, ResourceClientConfigsView):
    lookup_field = 'collection'
    model = Collection
    queryset = Collection.objects.filter(is_active=True, version=HEAD)


class ReferenceExpressionResolveView(APIView):
    parser_classes = ANY_JSON_PARSER_CLASSES
    serializer_class = ReferenceExpressionResolveSerializer

    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    def get_namespace(self):
        """
        ?namespace= is the namespace of every expression that doesn't name its own. Clients such as the Mapper send
        their project's owner to choose which URL registries apply, so it is used only while the resolver uses the
        registries. Without them a namespace limits a canonical URL to that owner's repositories, and such a client
        would stop resolving every canonical URL its owner doesn't hold.
        """
        namespace = self.request.query_params.get('namespace')
        return namespace if namespace and Toggle.get(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE) else None

    def get_registry_entry_url(self, entry):
        """An org's registry entry is named only to those its registry answers: see URLRegistryBaseView.initial"""
        org = get(entry, 'organization')
        if org and not (org.is_active and UserProfile.can_user_view(self.request.user, org)):
            return None
        return get(entry, 'relative_uri')

    def get_results(self):
        data = self.request.data
        if not isinstance(data, list):
            data = [data]

        from core.common.models import ConceptContainerModel
        namespace = self.get_namespace()
        results = []
        for expression in data:
            instance, registry_entry = ConceptContainerModel.resolve_expression_to_version(expression, namespace)
            if instance:
                result = {
                    **ReferenceExpressionResolveSerializer(instance).data,
                    'request': expression,
                    'resolution_url': instance.resolution_url,
                    'url_registry_entry': self.get_registry_entry_url(registry_entry)
                }
                if instance.id and not instance.has_view_access(self.request.user):
                    result['resolved'] = False  # a repo the requester can't view is reported as unresolved
                elif instance.id:
                    is_collection = isinstance(instance, Collection)
                    from core.sources.serializers import SourceListSerializer, SourceVersionListSerializer
                    if instance.is_head:
                        serializer_klass = CollectionListSerializer if is_collection else SourceListSerializer
                    else:
                        serializer_klass = CollectionVersionListSerializer if is_collection \
                            else SourceVersionListSerializer
                    result = {**result, "result": serializer_klass(instance).data}
                results.append(result)

        return results

    @swagger_auto_schema(
        responses={
            200: ReferenceExpressionResolveSerializer(many=True)
        },
        manual_parameters=[
            openapi.Parameter(
                'namespace', openapi.IN_QUERY, type=openapi.TYPE_STRING,
                description='Namespace (/orgs/{org}/ or /users/{user}/) for the expressions that name none. '
                            'Used only while canonical URLs resolve through the URL registries')
        ],
        request_body=openapi.Schema(
            type=openapi.TYPE_ARRAY,
            items=openapi.Schema(
                type=openapi.TYPE_OBJECT,
                properties={
                    'url': openapi.Schema(type=openapi.TYPE_STRING),
                    'version': openapi.Schema(type=openapi.TYPE_STRING),
                    'namespace': openapi.Schema(type=openapi.TYPE_STRING),
                },
                required=['url', 'version']
            )
        ),
    )
    def post(self, _):
        return Response(self.get_results(), status=status.HTTP_200_OK)


class CollectionVersionExpansionProcessingView(CollectionVersionExpansionBaseView):
    writes_content = False  # its POST only clears a processing flag

    def get_permissions(self):
        """Checked against the collection version. Clearing the flag needs staff or edit access to it."""
        if self.request.method == 'POST':
            return [CanEditConceptDictionary(), ]

        return [CanViewConceptDictionary(), ]

    def get(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        expansion = self.get_object()
        response = Response(status=200)
        response.content = expansion.is_processing
        return response

    def post(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        expansion = self.get_object()
        expansion.clear_processing()

        return Response(status=status.HTTP_200_OK)


class AbstractCollectionVersionsDiffView(BaseAPIView, TaskMixin):
    permission_classes = (IsAuthenticated, CanViewConceptDictionaryVersion)
    swagger_schema = None
    changelog = False

    def get_objects(self):
        version1_uri = self.request.data.get('version1')
        version2_uri = self.request.data.get('version2')
        version1 = get_object_or_404(Collection.objects.filter(uri=version1_uri))
        version2 = get_object_or_404(Collection.objects.filter(uri=version2_uri))
        if (version1.created_at > version2.created_at) or (version1.is_head and not version2.is_head):
            version1, version2 = version2, version1
        self.check_object_permissions(self.request, version1)
        self.check_object_permissions(self.request, version2)
        if not version1.expansion or not version2.expansion:
            raise Http400('Both collection versions must have a default expansion to compare.')
        return version1, version2

    def get_verbosity(self):
        try:
            return int(self.request.query_params.get('verbosity', 0) or self.request.data.get('verbosity', 0) or 0)
        except:  # pylint: disable=bare-except
            return 0

    def get_summary(self):
        """How many rows of each section a changelog keeps, when it's asked as a summary: ?summary=<rows>"""
        try:
            return max(int(self.request.query_params.get('summary') or self.request.data.get('summary') or 0), 0)
        except (TypeError, ValueError, OverflowError):
            return 0

    def get_format_type(self):
        return self.request.query_params.get('output', 'json')

    def post(self, _, **kwargs):  # pylint: disable=unused-argument
        version1, version2 = self.get_objects()
        format_type = self.get_format_type() if self.changelog else 'json'
        task_args = (version1.uri, version2.uri, self.changelog, self.get_verbosity(), format_type)
        summary = self.get_summary()
        if summary:  # only then, so a worker that is older than this still takes an ordinary call
            task_args += (False, summary)
        result = self.perform_task(collection_version_compare, task_args)

        if isinstance(result, Response):
            return result

        return Response(result)


class CollectionVersionsComparisonView(AbstractCollectionVersionsDiffView):
    changelog = False


class CollectionVersionsChangelogView(AbstractCollectionVersionsDiffView):
    changelog = True


class AbstractExpansionsDiffView(BaseAPIView, TaskMixin):
    permission_classes = (IsAuthenticated, CanViewConceptDictionaryVersion)
    swagger_schema = None
    changelog = False

    def get_objects(self):
        expansion1_uri = self.request.data.get('expansion1')
        expansion2_uri = self.request.data.get('expansion2')
        expansion1 = get_object_or_404(Expansion.objects.filter(uri=expansion1_uri))
        expansion2 = get_object_or_404(Expansion.objects.filter(uri=expansion2_uri))
        if expansion1.created_at > expansion2.created_at:
            expansion1, expansion2 = expansion2, expansion1
        self.check_object_permissions(self.request, expansion1.collection_version)
        self.check_object_permissions(self.request, expansion2.collection_version)
        return expansion1, expansion2

    def get_verbosity(self):
        try:
            return int(self.request.query_params.get('verbosity', 0) or self.request.data.get('verbosity', 0) or 0)
        except:  # pylint: disable=bare-except
            return 0

    def get_format_type(self):
        return self.request.query_params.get('output', 'json')

    def post(self, _, **kwargs):  # pylint: disable=unused-argument
        expansion1, expansion2 = self.get_objects()
        format_type = self.get_format_type() if self.changelog else 'json'
        result = self.perform_task(
            expansion_compare,
            (expansion1.uri, expansion2.uri, self.changelog, self.get_verbosity(), format_type)
        )

        if isinstance(result, Response):
            return result

        return Response(result)


class ExpansionsComparisonView(AbstractExpansionsDiffView):
    changelog = False


class ExpansionsChangelogView(AbstractExpansionsDiffView):
    changelog = True
