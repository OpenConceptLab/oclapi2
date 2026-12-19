import time

from cid.locals import get_cid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q as DjangoQ
from django.http import Http404
from django.views.decorators.cache import cache_page
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from elasticsearch_dsl import Q
from pydash import get, compact
from rest_framework import status
from rest_framework.generics import RetrieveAPIView, DestroyAPIView, ListCreateAPIView, RetrieveUpdateDestroyAPIView, \
    UpdateAPIView, ListAPIView
from rest_framework.mixins import CreateModelMixin
from rest_framework.permissions import IsAdminUser, AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.bundles.models import Bundle
from core.bundles.serializers import BundleSerializer
from core.collections.documents import CollectionDocument
from core.common import ERRBIT_LOGGER
from core.common.constants import (
    HEAD, LATEST, INCLUDE_INVERSE_MAPPINGS_PARAM, INCLUDE_RETIRED_PARAM, ACCESS_TYPE_NONE, LIST_DEFAULT_LIMIT, ALL,
    OWNER_URL_PARAM, RELEASED_PARAM, ANY_CONCEPT_VERSION_PARAM, SEARCH_PARAM)
from core.common.exceptions import Http400, Http403, Http409
from core.common.mixins import ListWithHeadersMixin, ConceptDictionaryMixin
from core.capabilities.constants import MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, WRITE_ACTION_EDIT
from core.capabilities.exceptions import UsageRefused
from core.capabilities.policy import get_capability_policy
from core.capabilities.writes import check_write, get_write_target
from core.capacity.constants import ENDPOINT_MATCH, ENDPOINT_RERANK
from core.capacity.limiter import CapacityLimitMixin
from core.common.permissions import CanUseMapper
from core.common.search import CustomESSearch, Reranker, RerankerUnavailable, RerankBudget, get_visible_repo_criteria
from core.common.swagger_parameters import (
    q_param, limit_param, sort_desc_param, page_param, sort_asc_param, verbose_param,
    include_facets_header, updated_since_param, include_inverse_mappings_param, include_retired_param,
    compress_header, include_source_versions_param, include_collection_versions_param, cascade_method_param,
    cascade_map_types_param, cascade_exclude_map_types_param, cascade_hierarchy_param, cascade_mappings_param,
    cascade_levels_param, cascade_direction_param, cascade_view_hierarchy, return_map_types_param,
    omit_if_exists_in_param, equivalency_map_types_param, search_from_latest_repo_header, owner_url_param,
    any_concept_version_param, membership_released_param,
    match_semantic_param, match_best_match_param, match_num_candidates_param, match_k_nearest_param,
    match_brief_param, match_encoder_model_param, match_reranker_param, match_offset_param)
from core.common.tasks import delete_concept, make_hierarchy
from core.common.throttling import ThrottleUtil
from core.common.utils import (generate_temp_version, get_truthy_values, to_int,
                               drop_version, get_falsy_values, parse_id, get_event_metadata, split_canonical,
                               is_canonical_uri, to_snake_case, parse_boolean_query_param)
from core.common.views import SourceChildCommonBaseView, SourceChildExtrasView, \
    SourceChildExtraRetrieveUpdateDestroyView, BaseAPIView
from core.concepts.constants import (
    CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY,
    PARENT_VERSION_NOT_LATEST_CANNOT_UPDATE_CONCEPT, HEADER_RERANKED,
)
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept, ConceptName
from core.concepts.permissions import CanViewParentDictionary, CanEditParentDictionary, CanAdministerParentDictionary
from core.concepts.search import ConceptFacetedSearch, ConceptFuzzySearch
from core.concepts.serializers import (
    ConceptDetailSerializer, ConceptListSerializer, ConceptDescriptionSerializer, ConceptNameSerializer,
    ConceptVersionDetailSerializer,
    ConceptVersionListSerializer, ConceptSummarySerializer, ConceptMinimalSerializer,
    ConceptChildrenSerializer, ConceptParentsSerializer, ConceptLookupListSerializer, ConceptChecksumSerializer,
    get_viewable_concepts, get_collection_uri_from_view)
from core.mappings.serializers import MappingListSerializer
from core.sources.clone_limits import clone_limit_error_detail, clone_lock, get_clone_budget
from core.sources.models import CloneError, CloneLimitExceeded
from core.tasks.models import Task

TRUTHY = get_truthy_values()
FALSY = get_falsy_values()


class ConceptBaseView(SourceChildCommonBaseView):
    lookup_field = 'concept'
    model = Concept
    queryset = Concept.objects.filter(is_active=True)
    document_model = ConceptDocument
    facet_class = ConceptFacetedSearch
    es_fields = Concept.es_fields
    default_filters = {}

    def get_detail_serializer(self, obj, data=None, files=None, partial=False):
        return ConceptDetailSerializer(obj, data, files, partial, context={'request': self.request})

    def get_queryset(self):
        return self.keep_to_viewable_query_versions(Concept.get_base_queryset(
            self.params, self.get_viewable_query_collection_versions(), self.request.user))

    def set_parent_resource(self, __pop=True):
        parent_resource = None
        source = self.kwargs.pop('source', None) if __pop else self.kwargs.get('source', None)
        collection = self.kwargs.pop('collection', None) if __pop else self.kwargs.get('collection', None)
        container_version = self.kwargs.pop('version', HEAD) if __pop else self.kwargs.get('version', HEAD)
        filters = self.get_parent_owner_filters()
        if source:
            parent_resource = self.get_url_source_version(source, container_version or HEAD, filters)
        if collection:
            from core.collections.models import Collection
            parent_resource = Collection.get_version(collection, container_version or HEAD, filters)
        self.kwargs['parent_resource'] = self.parent_resource = parent_resource


def cache_public_source_lookup(view_func):
    """Caches lookups of public sources only: a cached response is served to anyone,
    without the view's access check."""
    cached_view_func = cache_page(timeout=60 * 60 * 24, key_prefix='cache_lookup')(view_func)

    def wrapper(request, *args, **kwargs):
        from core.sources.models import Source
        owner_filters = None
        if 'org' in kwargs:
            owner_filters = {'organization__mnemonic': kwargs['org']}
        elif 'user' in kwargs:
            owner_filters = {'user__username': kwargs['user']}
        source = Source.get_version(kwargs['source'], HEAD, owner_filters) if owner_filters and kwargs.get(
            'source') else None
        if source and source.public_can_view:
            return cached_view_func(request, *args, **kwargs)
        return view_func(request, *args, **kwargs)

    return wrapper


# this is a cached view for public sources (expiry 24 hours)
# used for TermBrowser forms lookup values -- map-types/locales/datatypes/etc
class ConceptLookupValuesView(ListAPIView, BaseAPIView):  # pragma: no cover
    serializer_class = ConceptLookupListSerializer
    permission_classes = (AllowAny, )

    def set_parent_resource(self):
        parent_resource = None
        source = self.kwargs.get('source', None)
        if 'org' in self.kwargs:
            filters = {'organization__mnemonic': self.kwargs['org']}
        else:
            username = self.request.user.username if self.user_is_self else self.kwargs.get('user')
            filters = {'user__username': username}
        if source:
            from core.sources.models import Source
            parent_resource = Source.get_version(source, HEAD, filters)
        self.kwargs['parent_resource'] = self.parent_resource = parent_resource

    def get_queryset(self):
        self.set_parent_resource()
        if self.parent_resource and self.parent_resource.has_view_access(self.request.user):
            queryset = self.parent_resource.concepts_set.filter(id=F('versioned_object_id'))
            if self.is_verbose():
                queryset = queryset.prefetch_related('names')
            return queryset

        raise Http404()


# this is a cached view (expiry 24 hours)
# driver from settings.DEFAULT_LOCALES_REPO_URI
class ConceptDefaultLocalesView(ListAPIView, BaseAPIView):  # pragma: no cover
    serializer_class = ConceptLookupListSerializer
    permission_classes = (AllowAny, )

    def get_queryset(self):
        from core.sources.models import Source
        source = Source.objects.filter(uri=settings.DEFAULT_LOCALES_REPO_URI).first()
        if source:
            queryset = source.concepts_set.filter(id=F('versioned_object_id'))
            if self.is_verbose():
                queryset = queryset.prefetch_related('names')
            return queryset

        raise Http404()


class ConceptHierarchyMixin:
    def get_source_version(self):
        """The source version named in the URL, or None for HEAD (latest included, when it is HEAD) and collections."""
        if '_source_version' not in self.__dict__:
            repo_version = self.find_source_version()
            self._source_version = None if get(repo_version, 'is_head') else repo_version
        return self._source_version

    def find_source_version(self):
        source, version = self.kwargs.get('source'), self.kwargs.get('version')
        if not source or not version or version == HEAD:
            return None
        from core.sources.models import Source
        if 'org' in self.kwargs:
            filters = {'organization__mnemonic': self.kwargs['org']}
        else:
            filters = {'user__username': self.request.user.username if self.user_is_self else self.kwargs.get('user')}
        if version == LATEST:
            return Source.find_latest_release_for({**filters, 'mnemonic': source}, self.request.user)
        return Source.get_version(source, version, filters)

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'repo_version': self.get_source_version()}

    def get_hierarchy_queryset(self, instance, relation):
        repo_version = self.get_source_version()
        if repo_version:
            return instance.get_version_hierarchy_queryset(relation, repo_version)
        return instance.get_hierarchy_related_queryset(relation)


class ConceptListView(ConceptHierarchyMixin, ConceptBaseView, ListWithHeadersMixin, CreateModelMixin):
    is_page_size_capped = True
    serializer_class = ConceptListSerializer

    def get_permissions(self):
        if self.request.method == 'POST':
            return [CanEditParentDictionary(), ]

        return [CanViewParentDictionary(), ]

    def get_serializer_class(self):
        method = self.request.method
        is_get = method == 'GET'

        if is_get and self.is_brief():
            if self.is_checksums():
                return ConceptChecksumSerializer
            return ConceptMinimalSerializer
        if (is_get and self.is_verbose()) or method == 'POST':
            return ConceptDetailSerializer

        return ConceptListSerializer

    def should_page_by_ids(self):
        return 'source' in self.kwargs and bool(get(self, 'parent_resource.is_head'))

    def is_sliced(self):
        result = super().is_sliced()
        if result:
            return result
        parent = get(self, 'parent_resource')

        return 'source' in self.kwargs and parent and not parent.is_head

    def get_queryset(self):
        is_latest_version = 'collection' not in self.kwargs and (
                'version' not in self.kwargs or get(self.kwargs, 'version') == HEAD
        )
        parent = get(self, 'parent_resource')
        is_source_nested = 'source' in self.kwargs
        only_hierarchy_root = self.request.query_params.get('onlyHierarchyRoot', False) in TRUTHY and is_source_nested
        if parent:
            if only_hierarchy_root:
                queryset = Concept.objects.filter(id=parent.hierarchy_root_id).filter()
            elif parent.is_head:
                queryset = Concept.apply_attribute_based_filters(
                    parent.concepts_set, self.params).filter(is_active=True)
            else:
                limit = to_int(self.limit, LIST_DEFAULT_LIMIT)  # capped, so later pages start where the first ended
                page = to_int(self.params.get('page'), 1)
                offset = (page - 1) * limit
                through_qs = Concept.sources.through.objects.filter(source_id=parent.id)
                filters = Concept.get_filters_for_criterion(
                    {k: v for k, v in self.params.items() if k not in ['is_latest']}, 'concept')
                only_parent_less = self.request.query_params.get('onlyParentLess', False) in TRUTHY
                self.total_count = self.count_repo_version_members(
                    through_qs, filters, 'concept', None if only_parent_less else parent.active_concepts)
                queryset = Concept.objects.filter(
                    id__in=through_qs.filter(
                        **filters, concept__is_active=True
                    ).values_list('concept_id', flat=True).order_by('-concept_id')[offset:offset+limit]
                )
        else:
            queryset = super().get_queryset()

        if is_latest_version:
            queryset = queryset.filter(id=F('versioned_object_id'))
        if is_source_nested and self.request.query_params.get('onlyParentLess', False) in TRUTHY:
            queryset = queryset.filter(parent_concepts__isnull=True)
        queryset = queryset.prefetch_related('names')
        if not self.is_brief():
            queryset = queryset.prefetch_related('descriptions').select_related('created_by', 'updated_by')

        if not parent:
            user = self.request.user
            is_anonymous = get(user, 'is_anonymous')
            is_staff = get(user, 'is_staff')
            if is_anonymous:
                queryset = queryset.exclude(public_access=ACCESS_TYPE_NONE)
            elif not is_staff:
                queryset = Concept.apply_user_criteria(queryset, user)

        return queryset

    def _set_source_versions(self):
        """
        The source versions a fuzzy search's `source_version` names: each one the requester can view, or 401/403.
        Expressions that don't resolve to a source version are skipped.
        """
        from core.sources.models import Source
        source_versions = []
        for version_url in compact((self.request.query_params.dict().get('source_version', '')).split(',')):
            try:
                source_version, _ = Source.resolve_expression_to_version(version_url)
            except ValueError:  # an expression that can't be parsed
                continue
            if source_version.id and isinstance(source_version, Source):
                self.check_view_access(self.request, source_version)
                source_versions.append(source_version)
        self._source_versions = source_versions

    @swagger_auto_schema(
        manual_parameters=[
            q_param, limit_param, sort_desc_param, sort_asc_param, page_param, verbose_param,
            include_retired_param, include_inverse_mappings_param, updated_since_param,
            include_facets_header, compress_header, search_from_latest_repo_header
        ]
    )
    def get(self, request, *args, **kwargs):
        self.set_fuzzy_search_targets()
        self.set_parent_resource(False)
        return self.list(request, *args, **kwargs)

    def head(self, request, **kwargs):
        self.set_fuzzy_search_targets()
        return super().head(request, **kwargs)

    def set_fuzzy_search_targets(self):
        if self.is_fuzzy_search:
            self._set_source_versions()
            self._extra_filters = None

    def post(self, request, **_):
        self.set_parent_resource()
        if not self.parent_resource or isinstance(request.data, list):
            raise Http404()
        self.check_object_permissions(request, self.parent_resource)
        concept_id = get(request.data, 'id') or generate_temp_version()
        data = {**request.data, 'parent_id': self.parent_resource.id, 'id': concept_id, 'name': concept_id}
        data['mappings_payload'] = data.pop('mappings', [])
        serializer = self.get_serializer(data=data)
        if serializer.is_valid():
            serializer.save()
            if serializer.is_valid():
                headers = self.get_success_headers(serializer.data)
                return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ConceptSummaryView(ConceptBaseView, RetrieveAPIView):
    serializer_class = ConceptSummarySerializer

    def get_object(self, queryset=None):
        if 'collection' in self.kwargs:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        queryset = self.get_queryset()

        if 'concept_version' not in self.kwargs:
            queryset = queryset.filter(id=F('versioned_object_id'))

        instance = queryset.first()

        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)

        return instance


class ConceptCollectionMembershipView(ConceptBaseView, ListWithHeadersMixin):
    is_searchable = False  # its list is the membership query, which q narrows (get_queryset)
    facet_class = None  # a concept search's facets aren't this list's
    document_model = CollectionDocument  # an empty typed CSV export takes its columns from it
    default_qs_sort_attr = ['-created_at', '-id']  # newest first, and stable across pages

    def get_serializer_class(self):
        from core.collections.serializers import CollectionVersionListSerializer
        return CollectionVersionListSerializer

    def get_object(self, queryset=None):
        queryset = self.keep_to_viewable_query_versions(Concept.get_base_queryset(
            self.params, self.get_viewable_query_collection_versions(), self.request.user))
        if 'concept_version' not in self.kwargs and 'version' not in self.kwargs:  # a repo version holds its own row
            queryset = queryset.filter(id=F('versioned_object_id'))
        instance = queryset.first()

        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)

        return instance

    def get_owner_filters(self, instance):
        """ownerUrl's owner (`*`: every owner), else the concept's source's owner."""
        owner_url = self.request.query_params.get(OWNER_URL_PARAM)
        if not owner_url:
            return {'organization_id': instance.parent.organization_id, 'user_id': instance.parent.user_id}
        if owner_url == ALL:
            return {}
        parts = compact(owner_url.split('/'))
        if len(parts) != 2 or parts[0] not in ('orgs', 'users'):
            raise Http400(f'{OWNER_URL_PARAM} must be an owner URL, such as /orgs/CIEL/, or {ALL} for every owner.')
        return {'organization__mnemonic': parts[1]} if parts[0] == 'orgs' else {'user__username': parts[1]}

    def get_queryset(self):
        instance = self.get_object()
        params = self.request.query_params
        queryset = instance.get_collection_versions_holding(
            self.request.user, self.get_owner_filters(instance),
            released=parse_boolean_query_param(self.request, RELEASED_PARAM),
            any_version=params.get(ANY_CONCEPT_VERSION_PARAM) in get_truthy_values(), annotate=not params.get('csv'))
        search = params.get(SEARCH_PARAM)
        if search:
            queryset = queryset.filter(
                DjangoQ(mnemonic__icontains=search) | DjangoQ(name__icontains=search) |
                DjangoQ(organization__mnemonic__icontains=search) | DjangoQ(user__username__icontains=search))
        return queryset

    def serialize_list(self, results, paginator=None):
        from core.collections.models import Collection
        results = list(results)
        if not self.request.query_params.get('csv'):  # a CSV export's rows are values(), not versions
            Collection.load_previous_version_uris(results, self.request.user)
        return super().serialize_list(results, paginator)

    @swagger_auto_schema(manual_parameters=[owner_url_param, membership_released_param, any_concept_version_param])
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class ConceptRetrieveUpdateDestroyView(ConceptHierarchyMixin, ConceptBaseView, RetrieveAPIView, UpdateAPIView,
                                       DestroyAPIView):
    serializer_class = ConceptDetailSerializer

    def is_container_version_specified(self):
        return 'version' in self.kwargs

    def get_object(self, queryset=None):
        queryset = self.get_queryset()
        if not self.is_container_version_specified():
            queryset = queryset.filter(id=F('versioned_object_id'))
        instance = queryset.first()
        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)

        instance.get_checksums()
        for version in instance.versions:
            version.get_checksums()

        return instance

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewParentDictionary(), ]

        # async/db hard deletes are power operations reserved for repo admins (the dictionary's
        # owner/org-members) and platform staff. A regular HEAD-only hard delete stays open to any
        # repo editor. The HEAD-only safety check (409 for non-staff) is enforced in the handlers.
        if (
                self.request.method == 'DELETE' and self.is_hard_delete_requested() and
                (self.is_async_requested() or self.is_db_delete_requested())
        ):
            return [CanAdministerParentDictionary(), ]

        return [CanEditParentDictionary(), ]

    def update(self, request, *args, **kwargs):
        if self.is_container_version_specified():
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        self.object = self.get_object()
        real_partial = kwargs.get('partial', False)
        partial = kwargs.pop('partial', True)
        self.parent_resource = self.object.parent

        if self.parent_resource != self.parent_resource.head:
            return Response(
                {'non_field_errors': PARENT_VERSION_NOT_LATEST_CANNOT_UPDATE_CONCEPT},
                status=status.HTTP_400_BAD_REQUEST
            )
        self.object = self.object.clone()
        data = request.data.copy()
        data['mappings_payload'] = data.pop('mappings', [])
        serializer = self.get_serializer(
            self.object, data=data, partial=partial, is_patch=real_partial)
        success_status_code = status.HTTP_200_OK

        if serializer.is_valid():
            self.object = serializer.save()
            if serializer.is_valid():
                return Response(serializer.data, status=success_status_code)

        if Concept.is_standard_checksum_error(serializer.errors):
            return Response(serializer.errors, status=status.HTTP_208_ALREADY_REPORTED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def is_db_delete_requested(self):
        return self.request.query_params.get('db', None) in TRUTHY

    def _db_hard_delete(self):
        parent_filters = Concept.get_parent_and_owner_filters_from_kwargs(self.kwargs)
        concepts = Concept.objects.filter(mnemonic=self.kwargs['concept'], **parent_filters)
        concept = concepts.filter(id=F('versioned_object_id')).first()
        if not concept:
            raise Http404()
        self.check_object_permissions(self.request, concept)

        # The raw delete skips the cascade path, so re-apply the HEAD-only guard non-staff would
        # otherwise hit in `_hard_delete`, keeping snapshotted concepts protected from `db=true`.
        if not IsAdminUser().has_permission(self.request, self) and (
                concept.belongs_to_non_head_source_version() or
                concept.has_pending_source_version_seed()
        ):
            return Response(
                {'detail': CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY},
                status=status.HTTP_409_CONFLICT,
            )

        parent = concept.parent
        from core.collections.models import Expansion
        # a raw delete takes the membership rows without the model's delete, so expansions holding them go first
        concept_ids = list(concepts.values_list('id', flat=True))
        after_delete = Expansion.mark_health_not_current_for_members('concepts', concept_ids)
        recount = Concept.recount_source_versions_after_delete(concept_ids)
        result = concepts.delete()
        after_delete()
        recount()
        parent.update_concepts_count()
        return Response(result, status=status.HTTP_204_NO_CONTENT)

    def _hard_delete(self, request, concept):
        parent = concept.parent
        with transaction.atomic():
            # Source version creation locks the same HEAD row before registering its seed task.
            parent.__class__.objects.select_for_update().get(id=concept.parent_id)
            locked_concepts = list(Concept.objects.select_for_update().filter(
                parent_id=concept.parent_id,
                versioned_object_id=concept.versioned_object_id,
            ))
            versioned_concept = next(
                (candidate for candidate in locked_concepts if candidate.id == concept.id),
                None,
            )
            if not versioned_concept:
                raise Http404()

            is_admin = IsAdminUser().has_permission(request, self)
            if not is_admin and (
                    versioned_concept.belongs_to_non_head_source_version() or
                    versioned_concept.has_pending_source_version_seed()
            ):
                return Response(
                    {'detail': CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY},
                    status=status.HTTP_409_CONFLICT,
                )

            if self.is_async_requested():
                task = Task.new(queue='default', user=request.user, name=delete_concept.__name__)
                delete_concept.apply_async((concept.id,), queue=task.queue, task_id=task.id)
                return Response(status=status.HTTP_204_NO_CONTENT)

            # Versions reference the versioned concept with on_delete=CASCADE.
            # Deleting the root removes every HEAD-only version and its related rows.
            versioned_concept.delete()
        parent.update_concepts_count()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def destroy(self, request, *args, **kwargs):
        if self.is_container_version_specified():
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)
        is_hard_delete_requested = self.is_hard_delete_requested()
        if self.is_db_delete_requested() and is_hard_delete_requested:
            return self._db_hard_delete()

        concept = self.get_object()
        parent = concept.parent

        if is_hard_delete_requested:
            return self._hard_delete(request, concept)

        comment = request.data.get('update_comment', None) or request.data.get('comment', None)
        reason = request.data.get('retire_reason', None)
        errors = concept.retire(request.user, comment, reason)

        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        parent.update_concepts_count()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ConceptCascadeView(ConceptBaseView):
    serializer_class = BundleSerializer

    def get_object(self, queryset=None):
        queryset = self.get_queryset()
        if 'concept_version' not in self.kwargs and 'version' not in self.kwargs and 'collection' not in self.kwargs:
            queryset = queryset.filter(id=F('versioned_object_id'))
        uri_param = self.request.query_params.dict().get('uri')
        if uri_param:
            queryset = queryset.filter(**Concept.get_parent_and_owner_filters_from_uri(uri_param))

        if queryset.count() > 1 and not uri_param and 'collection' in self.kwargs:
            raise Http409()

        instance = queryset.first()

        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)
        return instance

    @swagger_auto_schema(
        manual_parameters=[
            cascade_method_param, cascade_map_types_param, cascade_exclude_map_types_param, return_map_types_param,
            cascade_hierarchy_param, cascade_mappings_param, cascade_levels_param,
            cascade_direction_param, cascade_view_hierarchy, include_retired_param,
            omit_if_exists_in_param, equivalency_map_types_param
        ]
    )
    def set_cascade_repo(self):
        """The repo the cascade runs over, from the URL. Query params can pick the root concept from another repo,
        so this one's view access is checked too."""
        self.set_parent_resource(False)
        if self.parent_resource and not self.parent_resource.has_view_access(self.request.user):
            raise Http404()

    def get_cascade_expansion(self):
        """The collection version's expansion the cascade walks; None for its default one."""
        return None

    def get(self, request, **kwargs):  # pylint: disable=unused-argument
        instance = self.get_object()
        self.set_cascade_repo()
        bundle = Bundle(
            root=instance, params=self.request.query_params, verbose=self.is_verbose(),
            repo_version=self.parent_resource, requested_url=self.request.get_full_path(), user=self.request.user,
            expansion=self.get_cascade_expansion()
        )
        bundle.cascade()
        return Response(BundleSerializer(bundle, context={'request': request}).data)


class ConceptCloneView(ConceptCascadeView):
    serializer_class = BundleSerializer

    def post(self, request, **kwargs):  # pylint: disable=unused-argument
        """
        body:
            {
                “source_uri”: “/orgs/MyOrg/sources/MySource/”, (cloneTo)
                “parameters”: { ….same as cascade… }
            }
        """
        clone_to_source = self.get_clone_to_source()
        self.set_cascade_repo()
        budget = get_clone_budget(request.user, clone_to_source.parent)
        parameters = dict(request.data.get('parameters') or {})
        parameters.pop('resource_budget', None)
        try:
            with clone_lock(request.user, budget):
                bundle = Bundle.clone(
                    self.get_object(), self.parent_resource, clone_to_source, request.user,
                    self.request.get_full_path(), self.is_verbose(), resource_budget=budget, **parameters
                )
            return Response(BundleSerializer(bundle, context={'request': request}).data)
        except CloneLimitExceeded as ex:
            return Response(clone_limit_error_detail(budget, ex.requested), status=status.HTTP_403_FORBIDDEN)
        except CloneError as ex:
            return Response({'errors': ex.errors}, status=status.HTTP_400_BAD_REQUEST)

    def get_clone_to_source(self):
        source_uri = self.request.data.get('source_uri')
        if not source_uri:
            raise Http400()
        from core.sources.models import Source
        source = Source.objects.filter(uri=source_uri).first()
        if not source:
            raise Http404()
        if not source.has_edit_access(self.request.user):
            raise Http403()
        check_write(self.request.user, get_write_target(source), WRITE_ACTION_EDIT)
        return source


class ConceptChildrenView(ConceptHierarchyMixin, ConceptBaseView, ListWithHeadersMixin):
    is_page_size_capped = True
    is_searchable = False  # a search would list the repo's concepts, not this concept's hierarchy
    serializer_class = ConceptChildrenSerializer
    default_qs_sort_attr = ['mnemonic', 'id']  # id breaks ties, so pages never repeat or skip a child

    def get_queryset(self):
        queryset = super().get_queryset()
        if 'version' not in self.kwargs or self.kwargs['version'] == HEAD:
            queryset = queryset.filter(id=F('versioned_object_id'))
        instance = queryset.first()
        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)
        return get_viewable_concepts(self.get_hierarchy_queryset(instance, 'child_concepts'), self.request)

    def filter_queryset(self, queryset=None):  # annotated here, not in get_queryset, to keep it out of CSV exports
        return Concept.annotate_has_children(super().filter_queryset(queryset), self.get_source_version())

    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class ConceptParentsView(ConceptHierarchyMixin, ConceptBaseView, ListWithHeadersMixin):
    is_page_size_capped = True
    is_searchable = False  # a search would list the repo's concepts, not this concept's hierarchy
    serializer_class = ConceptParentsSerializer
    default_qs_sort_attr = ['-updated_at', 'id']  # id breaks ties, so pages never repeat or skip a parent

    def get_queryset(self):
        queryset = super().get_queryset()
        if 'version' not in self.kwargs or self.kwargs['version'] == HEAD:
            queryset = queryset.filter(id=F('versioned_object_id'))
        instance = queryset.first()
        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)
        return get_viewable_concepts(self.get_hierarchy_queryset(instance, 'parent_concepts'), self.request)

    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class ConceptReactivateView(ConceptBaseView, UpdateAPIView):
    serializer_class = ConceptDetailSerializer
    permission_classes = (CanEditParentDictionary, )

    def get_object(self, queryset=None):
        instance = self.get_queryset().filter(id=F('versioned_object_id')).first()
        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)
        return instance

    def update(self, request, *args, **kwargs):
        concept = self.get_object()
        comment = request.data.get('update_comment', None) or request.data.get('comment', None)
        errors = concept.unretire(request.user, comment)

        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        concept.parent.update_concepts_count()

        return Response(status=status.HTTP_204_NO_CONTENT)


class ConceptVersionsView(ConceptBaseView, ConceptDictionaryMixin, ListWithHeadersMixin):
    is_page_size_capped = True
    permission_classes = (CanViewParentDictionary,)

    def get_queryset(self):
        concept = super().get_queryset().filter(id=F('versioned_object_id')).first()
        if not concept:
            raise Http404()
        self.check_object_permissions(self.request, concept)
        return concept.versions

    def get_serializer_class(self):
        return ConceptVersionDetailSerializer if self.is_verbose() else ConceptVersionListSerializer

    @swagger_auto_schema(
        manual_parameters=[
            include_source_versions_param, include_collection_versions_param
        ]
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class ConceptMappingsView(ConceptHierarchyMixin, ConceptBaseView, ListWithHeadersMixin):
    is_page_size_capped = True
    serializer_class = MappingListSerializer
    permission_classes = (CanViewParentDictionary,)
    default_qs_sort_attr = ['map_type', 'sort_weight']

    def get_queryset(self):
        concept = super().get_queryset().first()
        if not concept:
            raise Http404()
        self.check_object_permissions(self.request, concept)
        include_retired = self.request.query_params.get(INCLUDE_RETIRED_PARAM) in TRUTHY  # 'false' leaves them out
        include_indirect_mappings = self.request.query_params.get(INCLUDE_INVERSE_MAPPINGS_PARAM, 'false') in TRUTHY
        is_collection = 'collection' in self.kwargs
        collection_version = self.kwargs.get('version', HEAD) if is_collection else None
        parent_uri = get_collection_uri_from_view(self, self.request) if is_collection else None
        repo_version = None if is_collection else self.get_source_version()
        if repo_version:
            mappings_queryset = concept.get_version_mappings(repo_version, include_indirect_mappings)
        elif include_indirect_mappings:
            mappings_queryset = concept.get_bidirectional_mappings_for_collection(
                parent_uri, collection_version
            ) if is_collection else concept.get_bidirectional_mappings()
        else:
            mappings_queryset = concept.get_unidirectional_mappings_for_collection(
                parent_uri, collection_version) if is_collection else concept.get_unidirectional_mappings()

        if not include_retired:
            mappings_queryset = mappings_queryset.exclude(retired=True)
        return mappings_queryset

    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)


class ConceptVersionRetrieveView(ConceptBaseView, RetrieveAPIView, DestroyAPIView):
    serializer_class = ConceptVersionDetailSerializer

    def get_permissions(self):
        if self.request.method == 'DELETE':
            return [IsAdminUser()]

        return [CanViewParentDictionary(), ]

    def get_object(self, queryset=None):
        instance = self.get_queryset().first()
        if not instance:
            raise Http404()
        self.check_object_permissions(self.request, instance)
        return instance

    def destroy(self, request, *args, **kwargs):
        obj = self.get_object()
        if self.is_hard_delete_requested():
            obj.delete()
        else:
            obj.soft_delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ConceptLabelListCreateView(ConceptBaseView, ListWithHeadersMixin, ListCreateAPIView):
    model = ConceptName
    parent_list_attribute = None
    default_qs_sort_attr = '-created_at'

    def get_permissions(self):
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewParentDictionary()]

        return [CanEditParentDictionary()]

    def get_object(self, queryset=None):
        instance = super().get_queryset().first()
        if not instance:
            raise Http404()
        self.check_object_permissions(self.request, instance)
        return instance

    def get_queryset(self):
        if not self.parent_list_attribute:
            return None

        instance = self.get_object()
        return getattr(instance, self.parent_list_attribute).all()

    def create(self, request, **_):  # pylint: disable=arguments-differ
        name = request.data.get('name', None)
        description = request.data.get('description', None)
        locale = name or description
        serializer = self.get_serializer(data=request.data.copy())
        if locale and serializer.is_valid():
            serializer = self.get_serializer(data=request.data)
            if serializer.is_valid():
                new_version = self.get_object().clone()
                new_version.comment = f'Added to {self.parent_list_attribute}: {locale}.'
                if name:
                    new_version.cloned_names = [*new_version.cloned_names, request.data]
                elif description:
                    new_version.cloned_descriptions = [*new_version.cloned_descriptions, request.data]
                errors = new_version.save_as_new_version(request.user)
                if errors:
                    return Response(errors, status=status.HTTP_400_BAD_REQUEST)
                locales = new_version.names if name else new_version.descriptions
                instance = locales.order_by('-id').first()
                serializer = self.get_serializer(instance)
            headers = self.get_success_headers(serializer.data)
            return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ConceptLocaleRetrieveUpdateDestroyView(ConceptBaseView, RetrieveUpdateDestroyAPIView):
    model = ConceptName
    parent_list_attribute = None
    default_qs_sort_attr = '-created_at'

    def get_permissions(self):
        """Checked against the concept's source: view access to read, staff or edit access to change."""
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewParentDictionary()]

        return [CanEditParentDictionary()]

    def get_queryset(self):
        if not self.parent_list_attribute:
            return None

        instance = self.get_resource_object()
        return getattr(instance, self.parent_list_attribute).all()

    def get_resource_object(self):
        instance = super().get_queryset().first()
        if not instance:
            raise Http404()
        self.check_object_permissions(self.request, instance)
        return instance

    def get_object(self, queryset=None):
        instance = get(self.get_resource_object(), self.parent_list_attribute).filter(id=self.kwargs['uuid']).first()
        if not instance:
            raise Http404()
        return instance

    def update(self, request, **_):  # pylint: disable=arguments-differ
        partial = True
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)

        if serializer.is_valid():
            subject_label_attr = f"cloned_{self.parent_list_attribute}"
            resource_instance = self.get_resource_object()
            locales = get(resource_instance, self.parent_list_attribute).exclude(id=self.kwargs['uuid'])
            new_version = resource_instance.clone()
            try:
                with transaction.atomic():
                    # New versions lock HEAD before rewriting locales, so lock it first here too or the two deadlock
                    resource_instance.lock_versioned_object()
                    if not get(resource_instance, self.parent_list_attribute).filter(id=self.kwargs['uuid']).exists():
                        raise Http404()  # a new version replaced this locale while the lock was awaited
                    saved_instance = serializer.save()
                    setattr(
                        new_version, subject_label_attr, [*[locale.clone() for locale in locales.all()], saved_instance]
                    )
                    new_version.comment = f'Updated {saved_instance.name} in {self.parent_list_attribute}.'
                    # (Un)retiring a locale doesn't affect the standard checksum, so skip the
                    # duplicate-version guard for it; content edits still change the checksum.
                    errors = new_version.save_as_new_version(
                        request.user, skip_duplicate_version_check='retired' in request.data)
                    if errors:
                        raise ValidationError(errors)
            except ValidationError as e:
                return Response(
                    get(e, 'message_dict') or get(e, 'error_dict') or str(e),
                    status=status.HTTP_400_BAD_REQUEST)

            return Response(serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, *args, **kwargs):
        instance = self.get_object()

        if instance:
            resource_instance = self.get_resource_object()
            new_version = resource_instance.clone()
            subject_label_attr = f"cloned_{self.parent_list_attribute}"
            labels = [
                name.clone() for name in getattr(resource_instance, self.parent_list_attribute).exclude(id=instance.id)
            ]
            retired_locale = instance.clone()
            retired_locale.retired = True
            if 'retire_reason' in request.data:
                retired_locale.retire_reason = request.data.get('retire_reason')
            labels.append(retired_locale)
            setattr(new_version, subject_label_attr, labels)
            new_version.comment = f'Retired {instance.name} in {self.parent_list_attribute}.'
            # Retiring a locale is an intentional change, but the standard checksum ignores the
            # locale `retired` flag, so skip the duplicate-version guard that would block it.
            errors = new_version.save_as_new_version(request.user, skip_duplicate_version_check=True)
            if errors:
                return Response(errors, status=status.HTTP_400_BAD_REQUEST)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ConceptDescriptionListCreateView(ConceptLabelListCreateView):
    serializer_class = ConceptDescriptionSerializer
    parent_list_attribute = 'descriptions'


class ConceptNameListCreateView(ConceptLabelListCreateView):
    serializer_class = ConceptNameSerializer
    parent_list_attribute = 'names'


class ConceptNameRetrieveUpdateDestroyView(ConceptLocaleRetrieveUpdateDestroyView):
    parent_list_attribute = 'names'
    serializer_class = ConceptNameSerializer


class ConceptDescriptionRetrieveUpdateDestroyView(ConceptLocaleRetrieveUpdateDestroyView):
    parent_list_attribute = 'descriptions'
    serializer_class = ConceptDescriptionSerializer


class ConceptExtrasView(SourceChildExtrasView, ConceptBaseView):
    serializer_class = ConceptDetailSerializer


class ConceptExtraRetrieveUpdateDestroyView(SourceChildExtraRetrieveUpdateDestroyView, ConceptBaseView):
    serializer_class = ConceptDetailSerializer
    model = Concept


class ConceptsHierarchyAmendAdminView(APIView):  # pragma: no cover
    swagger_schema = None
    permission_classes = (IsAdminUser, )

    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    @staticmethod
    def post(request):
        concept_map = request.data
        if not concept_map:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        task = Task.new(queue='default', user=request.user, name=make_hierarchy.__name__)
        result = make_hierarchy.apply_async((concept_map,), queue=task.queue, task_id=task.id)

        return Response(
            {
                'state': result.state,
                'username': request.user.username,
                'task': result.task_id,
                'queue': 'default'
            },
            status=status.HTTP_202_ACCEPTED
        )


def get_match_operations_attribution(request):
    """
    oclmap tags every $match call with an X-OCL-Event-Metadata header
    (core/services/attribution.js) carrying, among other things, `algorithm_id`
    and `map_project_id` - the same call has neither in its JSON body (map_config
    describes matching logic, not which single algorithm this call belongs to,
    and there's no project reference at all). oclapi2 doesn't otherwise parse
    this header (it's only forwarded to analytics - see
    AnalyticsEventEmitter.ALLOWED_REQUEST_HEADERS); this pulls just enough out
    of it to enrich the mapper.match_operations UsageEvent audit row. Best
    effort: a missing/malformed header never blocks the match, it only means
    the UsageEvent stays algorithm=None/map_project=None. The project's owner is
    the owner the use is for; with no project, the use is the user's own.
    """
    metadata = get_event_metadata(request)
    if not metadata:
        return None, None

    algorithm_id = metadata.get('algorithm_id')
    if algorithm_id is not None:
        algorithm_id = str(algorithm_id)[:100]  # UsageEvent.algorithm is a CharField(max_length=100)

    map_project = None
    map_project_id = parse_id(metadata.get('map_project_id'))
    if map_project_id is not None:
        from core.map_projects.models import MapProject
        # Only a project the user may edit: the id is client-supplied (this header), so without this a caller could
        # attribute their UsageEvent to, and count it for the owner of, a project that isn't theirs to work on.
        map_project = MapProject.editable_by(request.user).filter(id=int(map_project_id)).first()

    return algorithm_id, map_project


class MetadataToConceptsListView(CapacityLimitMixin, BaseAPIView):
    default_limit = 1
    score_threshold = 0.9
    score_threshold_semantic_very_high = 0.9
    serializer_class = ConceptListSerializer
    permission_classes = (IsAuthenticated, CanUseMapper)
    document_model = ConceptDocument  # the filters' collection facets count only versions the requester can view
    # set when a row's reranking was asked for and skipped, the rerank endpoint being unavailable
    rerank_skipped = False
    # the filters that match a concept row by the collections it's a member of
    COLLECTION_MEMBERSHIP_FILTERS = (
        'collection', 'collection_url', 'collection_owner_url', 'collection_version', 'expansion', 'expansion_url')
    es_fields = Concept.es_fields
    # Semantic kNN. Above ~1000 candidates ES compares far more vectors per clause for no gain in hits
    # (OpenConceptLab/ocl_online#255).
    num_candidates_default = 500
    num_candidates_max = 3000
    k_nearest_default = 100
    k_nearest_max = 100

    def get_throttles(self):
        return ThrottleUtil.get_match_throttles_by_user_plan(self.request.user)

    @classmethod
    def get_knn_params(cls, query_params):
        """numCandidates and kNearest, clamped so ES accepts them: 1 <= k <= num_candidates."""
        num_candidates = min(
            max(to_int(query_params.get('numCandidates'), cls.num_candidates_default), 1), cls.num_candidates_max)
        k_nearest = min(
            max(to_int(query_params.get('kNearest'), cls.k_nearest_default), 1), cls.k_nearest_max, num_candidates)
        return num_candidates, k_nearest

    def get_serializer_class(self):
        if self.is_brief():
            return ConceptMinimalSerializer
        if self.is_verbose():
            return ConceptDetailSerializer

        return ConceptListSerializer

    @staticmethod
    def _resolve_variants_repo(value):
        """Normalize the request's `variants` value into a dictionary URI or None.

        Lexical variant expansion is OFF by default — clients opt in. Same
        shape will apply to standard concept search (`?variants=...`) when
        that wiring lands.

        Returns the dictionary URI to use, or None to skip expansion entirely.

        Accepts:
        - missing / null / false / "false" / "0" → None (disabled, default)
        - true / "true" / "1" → DEFAULT_LEXICAL_VARIANTS_REPO
        - non-empty URI string → that URI
        """
        repo = None
        if value in TRUTHY:
            repo = settings.DEFAULT_LEXICAL_VARIANTS_REPO
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped:
                lower = stripped.lower()
                if lower in TRUTHY:
                    repo = settings.DEFAULT_LEXICAL_VARIANTS_REPO
                elif lower not in FALSY:
                    repo = stripped

        return repo

    def filter_queryset(self, _=None):  # pylint: disable=too-many-locals,too-many-statements
        is_core_user = self.request.user.is_core_group
        rows = self.request.data.get('rows')
        target_repo_url = self.request.data.get('target_repo_url')
        target_repo_params = self.request.data.get('target_repo')

        if not rows or (not target_repo_url and not target_repo_params):
            raise Http400()

        map_config = self.request.data.get('map_config', [])
        filters = self.request.data.get('filter', {})
        variants_repo = self._resolve_variants_repo(self.request.data.get('variants')) if is_core_user else None
        original_filters = filters.copy()
        include_retired = self.request.query_params.get(INCLUDE_RETIRED_PARAM) in TRUTHY
        num_candidates, k_nearest = self.get_knn_params(self.request.query_params)
        offset = max(to_int(self.request.GET.get('offset'), 0), 0)
        limit = max(to_int(self.request.GET.get('limit'), 0), 0) or self.default_limit
        page = max(to_int(self.request.GET.get('page'), 1), 1)
        start = offset or (page - 1) * limit
        end = start + limit
        is_semantic = self.request.query_params.get('semantic', None) in TRUTHY
        best_match = self.request.query_params.get('bestMatch', None) in TRUTHY
        score_threshold = self.score_threshold_semantic_very_high if is_semantic else self.score_threshold
        repo_params = self.get_repo_params(is_semantic, target_repo_params, target_repo_url, self.request.user)
        locale_filter = filters.pop('locale', None) if is_semantic else get(filters, 'locale', None)
        faceted_criterion = self.get_faceted_criterion(False, filters, minimum_should_match=1) if filters else None
        visible_repo_criteria = get_visible_repo_criteria(self.request.user)
        if visible_repo_criteria:
            faceted_criterion = Q(
                'bool', must=[visible_repo_criteria, faceted_criterion]) if faceted_criterion else visible_repo_criteria
        apply_for_name_locale = locale_filter and isinstance(locale_filter, str) and len(locale_filter.split(',')) == 1
        encoder_model = self.request.GET.get('encoder_model', None)
        reranker = self.request.GET.get('reranker', None) in TRUTHY
        score_to_sort = 'search_rerank_score' if reranker else 'search_normalized_score'
        cid = get_cid()
        target_repo_filter = filters.get('target_repo', None)
        # a collection's reference to a HEAD concept without a version holds HEAD's own concept row, not its newest
        # version: keep both rows then, as before, so the collection's members still match
        head_latest_only = not any(
            to_snake_case(key) in self.COLLECTION_MEMBERSHIP_FILTERS for key in original_filters)
        search_repo_url = f"/orgs/{repo_params.get('owner')}/sources/{repo_params.get('source')}/"
        is_bridge = (is_semantic and target_repo_filter and
                     drop_version(target_repo_filter) != search_repo_url)
        algorithm = ('ocl-bridge' if is_bridge else 'ocl-semantic') if is_semantic else 'ocl-search'
        results = []
        rerank_budget = RerankBudget()  # one for the whole request, across its rows
        for row in rows:
            start_time = time.time()
            search = ConceptFuzzySearch.search(
                row, target_repo_url, repo_params, include_retired,
                is_semantic, num_candidates, k_nearest, map_config, faceted_criterion, locale_filter,
                variants_repo=variants_repo, head_latest_only=head_latest_only,
            )
            print(f"[{cid}] ES Search built in {time.time() - start_time} seconds")
            start_time = time.time()
            search = search.params(track_total_hits=False, request_cache=True)
            es_search = CustomESSearch(search[start:end], ConceptDocument)
            name = row.get('name') or row.get('Name') if reranker else None
            es_search.to_queryset(False, True, False, name, encoder_model, rerank_budget=rerank_budget)
            row_reranker = bool(name) and es_search.reranked  # a row without a name isn't reranked
            self.rerank_skipped = self.rerank_skipped or (bool(name) and not es_search.reranked)
            if visible_repo_criteria:  # as the database has them now, so a stale index document can't show
                es_search.queryset = self.get_viewable_hits(es_search.queryset)
            print(f"[{cid}] ES Search (including reranker={reranker}) executed in {time.time() - start_time} seconds")
            start_time = time.time()
            result = {'row': row, 'results': [], 'map_config': map_config, 'filter': original_filters}
            for concept in es_search.queryset:
                concept._highlight = es_search.highlights.get(concept.id, {})  # pylint:disable=protected-access
                score_info = es_search.scores.get(concept.id, {})
                normalized_score = get(score_info, 'normalized') or 0
                self.apply_score(concept, is_semantic, score_info, score_threshold, row_reranker, limit)
                if not best_match or concept._match_type in ['medium', 'high', 'very_high']:  # pylint:disable=protected-access
                    if apply_for_name_locale:
                        concept._requested_locale = locale_filter  # pylint:disable=protected-access
                    serializer = ConceptDetailSerializer if self.is_verbose() else ConceptMinimalSerializer
                    data = serializer(concept, context={'request': self.request}).data
                    data['search_meta']['search_normalized_score'] = normalized_score * 100
                    data['search_meta']['algorithm'] = algorithm
                    result['results'].append(data)
            print(f"[{cid}] Concepts serialized in {time.time() - start_time} seconds")
            start_time = time.time()
            if 'results' in result:
                sort_key = score_to_sort if row_reranker else 'search_normalized_score'
                result['results'] = sorted(
                    result['results'], key=lambda res, key=sort_key: get(res, f'search_meta.{key}'), reverse=True)
            print(f"[{cid}] Concepts sorted in {time.time() - start_time} seconds")
            results.append(result)

        return results

    @staticmethod
    def apply_score(concept, is_semantic, scores, score_threshold, reranker, limit):  # pylint: disable=too-many-arguments,too-many-branches
        score = get(scores, 'raw') or 0
        normalized_score = get(scores, 'normalized') or 0
        rerank_score = get(scores, 'rerank') or 0

        concept._score = score  # pylint:disable=protected-access
        concept._normalized_score = normalized_score  # pylint:disable=protected-access
        if reranker:
            concept._rerank_score = rerank_score  # pylint:disable=protected-access
        highlight = concept._highlight  # pylint:disable=protected-access

        match_type = 'low'
        if limit > 1:
            if is_semantic:
                if reranker:
                    if normalized_score >= 0.9:
                        match_type = 'very_high'
                    elif normalized_score >= 0.65:
                        match_type = 'high'
                    elif normalized_score >= 0.5:
                        match_type = 'medium'
                else:
                    score_to_check = normalized_score if normalized_score is not None else score
                    if highlight.get('name', None) or score_to_check >= score_threshold:
                        match_type = 'very_high'
                    elif highlight.get('synonyms', None):
                        match_type = 'high'
                    elif highlight:
                        match_type = 'medium'
            else:
                if highlight.get('name', None):
                    match_type = 'very_high'
                elif highlight.get('synonyms', None):
                    match_type = 'high'
                elif highlight:
                    match_type = 'medium'
        else:
            match_type = 'very_high'

        concept._match_type = match_type  # pylint:disable=protected-access

    @staticmethod
    def get_target_repos_from_params(target_repo_params, version=None):
        """The sources target_repo describes, in the version passed, else the one it names, else HEAD."""
        from core.sources.models import Source
        owner = target_repo_params.get('owner')
        owner_type = (target_repo_params.get('owner_type') or '').lower()
        if owner_type in ['organization', 'orgs', 'org']:
            owner_criteria = DjangoQ(organization__mnemonic=owner)
        elif owner_type in ['user', 'userprofile', 'users']:
            owner_criteria = DjangoQ(user__username=owner)
        else:
            owner_criteria = DjangoQ(organization__mnemonic=owner) | DjangoQ(user__username=owner)
        return Source.objects.filter(
            owner_criteria, mnemonic=target_repo_params.get('source'),
            version=version or target_repo_params.get('source_version') or target_repo_params.get('version') or HEAD)

    @staticmethod
    def split_target_repo_url(target_repo_url):
        """
        target_repo_url and the version it names when that's HEAD or latest, which no repo version is stored at:
        /orgs/O/sources/S/HEAD/ and /orgs/O/sources/S/latest/ (or url|HEAD, url|latest, relative or canonical) give
        the bare URL and the version. A relative URL naming no version gives latest, which the bare URL means.
        Otherwise (url|v1 included, which the resolver reads) the URL as it is and None.
        """
        url, version = split_canonical(target_repo_url)
        if version is not None:
            return (url, version) if version in (HEAD, LATEST) else (target_repo_url, None)
        if is_canonical_uri(url):
            return target_repo_url, None
        parts = compact(url.split('?')[0].split('/'))
        if len(parts) == 4:
            return url, LATEST
        if len(parts) == 5 and parts[4] in (HEAD, LATEST):
            return '/' + '/'.join(parts[:4]) + '/', parts[4]
        return target_repo_url, None

    @staticmethod
    def get_newest_viewable_release(head, user):
        """The newest release of head's repo that isn't retired and user can view, else None."""
        releases = head.released_versions.filter(retired=False).exclude(version=HEAD)
        return head.__class__.get_viewable(releases, user).order_by('-created_at').first()

    @classmethod
    def resolve_head_or_latest(cls, head, version, user):
        """
        The version of head's source a $match for HEAD or latest searches: HEAD itself for HEAD; for latest, the
        newest release user can view, else HEAD (OpenConceptLab/ocl_online#779).
        """
        if version == HEAD:
            return head
        return cls.get_newest_viewable_release(head, user) or head

    @classmethod
    def get_repo_params(cls, is_semantic, target_repo_params, target_repo_url, user=None):
        """
        The repo from target_repo_url, else the one described by target_repo. HEAD and latest are resolved in both
        forms, and so is a target with no version, as latest: the newest release the user can view, else HEAD.
        Target repos the user can't view are reported as unresolvable.
        """
        requested_version = get(target_repo_params, 'source_version') or get(target_repo_params, 'version')
        repo = None
        resolved_latest = False  # whether the version searched is the one latest, or no version, resolved to
        if target_repo_url:
            url, url_version = cls.split_target_repo_url(target_repo_url)
            repo = ConceptFuzzySearch.get_target_repo(url)
            # target_repo's HEAD or latest applies to the URL's repo: the Mapper sends HEAD with the bare URL
            version = requested_version if requested_version in (HEAD, LATEST) else url_version
            if repo and version:
                repo = cls.resolve_head_or_latest(repo.head or repo, version, user)
                resolved_latest = version == LATEST
        if repo:
            if not repo.has_view_access(user):
                raise Http400(f'Unable to resolve "target_repo_url": "{target_repo_url}"')
            repo_params = ConceptFuzzySearch.get_repo_params(repo)
        elif target_repo_params:
            resolves = requested_version in (None, HEAD, LATEST)
            repos = list(cls.get_target_repos_from_params(target_repo_params, HEAD if resolves else None))
            if not repos or not all(target_repo.has_view_access(user) for target_repo in repos):
                raise Http400(f'Unable to resolve "target_repo": "{target_repo_params}"')
            if resolves:
                if len(repos) > 1:
                    # an organization and a user of that name each have the source: which one's HEAD or newest
                    # release is meant, and its own mapped codes, needs the owner type
                    raise Http400(
                        f'"target_repo" owner "{target_repo_params.get("owner")}" names both an organization and a '
                        f'user with this source: set "owner_type" to "Organization" or "User"')
                # the source's HEAD was checked; search the version it resolves to
                repos = [cls.resolve_head_or_latest(repos[0], requested_version or LATEST, user)]
                resolved_latest = requested_version != HEAD
            repo = repos[0]
            # search the repos that were checked, by their stored names: target_repo's own values may differ
            # in case or key names (e.g. "version", "org"), which the search filters would read differently
            repo_params = {'owner': repo.parent.mnemonic, 'source': repo.mnemonic, 'source_version': repo.version}
            owner_types = {target_repo.parent.resource_type for target_repo in repos}
            if len(owner_types) == 1:
                repo_params['owner_type'] = owner_types.pop()
        else:
            raise Http400(f'Unable to resolve "target_repo_url": "{target_repo_url}"')
        if is_semantic and not repo.has_semantic_match_algorithm:
            # each repo version keeps its own match algorithms, and only rows of a semantic version carry vectors,
            # so the version searched is the one checked
            if resolved_latest and not repo.is_head:
                raise Http400(
                    f'This repo version does not support semantic search: no version, or "latest", resolved to the '
                    f'release "{repo.version}"; name "HEAD" to search HEAD')
            raise Http400('This repo version does not support semantic search')
        return repo_params

    @swagger_auto_schema(
        operation_description='Find matching concepts across repositories using structured input data.',
        operation_summary='$match - Find matching concepts',
        manual_parameters=[
            verbose_param, include_retired_param, limit_param, page_param, match_offset_param,
            match_semantic_param, match_best_match_param, match_num_candidates_param,
            match_k_nearest_param, match_brief_param, match_encoder_model_param, match_reranker_param,
        ],
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            required=['rows'],
            properties={
                'target_repo_url': openapi.Schema(
                    type=openapi.TYPE_STRING,
                    description='Repository URL to match against. Either target_repo_url or target_repo is required.'
                ),
                'target_repo': openapi.Schema(
                    type=openapi.TYPE_OBJECT,
                    description='Alternative to target_repo_url. Object with owner, source, source_version, '
                                'owner_type fields.'
                ),
                'rows': openapi.Schema(
                    type=openapi.TYPE_ARRAY,
                    items=openapi.Schema(type=openapi.TYPE_OBJECT),
                    description='List of concept-like key-value pairs to match.'
                ),
                'map_config': openapi.Schema(
                    type=openapi.TYPE_ARRAY,
                    items=openapi.Schema(type=openapi.TYPE_OBJECT),
                    description='Optional list configuring mapping logic per row.'
                ),
                'filter': openapi.Schema(
                    type=openapi.TYPE_OBJECT,
                    description='Filtering criteria including locale and faceted filters.'
                ),
            }
        ),
        responses={
            200: 'List of matched results per input row',
            400: 'Missing required parameters (rows, target_repo_url/target_repo)',
            403: 'User does not have Mapper access',
        }
    )
    def post(self, request, **kwargs):  # pylint: disable=unused-argument
        # Semantic (kNN) and reranked matches are heavy calls: the capacity limit counts them, and in enforce mode
        # refuses them with a 429 before any quota is charged (OpenConceptLab/ocl_online#275).
        rows = request.data.get('rows')
        semantic = request.query_params.get('semantic', None) in TRUTHY
        reranker = request.query_params.get('reranker', None) in TRUTHY
        if not (isinstance(rows, list) and rows and (semantic or reranker)):
            return self.match(request)
        with self.capacity_gate(
                request, endpoint=ENDPOINT_MATCH, rows=len(rows), semantic=semantic, reranker=reranker) as gate:
            return gate.get_refusal_response() if gate.refused else self.match(request)

    def match(self, request):
        rows = request.data.get('rows')
        usage_event, already_consumed = None, False
        # one policy for the whole operation, so a failed search is reversed by the policy that consumed
        policy = get_capability_policy()
        if isinstance(rows, list) and rows:
            algorithm_id, map_project = get_match_operations_attribution(request)
            try:
                usage_event, already_consumed = policy.consume(
                    request.user, MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, units=len(rows), action='match_concepts',
                    algorithm=algorithm_id, map_project=map_project, owner=map_project.parent if map_project else None
                )
            except UsageRefused as ex:
                return Response(
                    {
                        'detail': 'You do not have Mapper match access.' if ex.no_access else
                        'Match operation limit reached.',
                        **ex.detail,
                    },
                    status=status.HTTP_403_FORBIDDEN
                )
        # Consumption happens before the search so a caller over its limit is rejected
        # without an ES query it was never going to get results from. If the search
        # itself then fails, that's not a successful match - reverse the units so a
        # flaky ES call doesn't use them up.
        try:
            results = self.filter_queryset()
        except Exception:
            if usage_event and not already_consumed:  # a replay consumed nothing
                policy.reverse(usage_event, usage_event.units)
            raise
        response = Response(results)
        if self.rerank_skipped:
            response[HEADER_RERANKED] = 'false'
        # num_returned is picked up by the analytics middleware as
        # APITransaction.item_count (see ocl_online#73).
        if isinstance(results, list):
            response['num_returned'] = sum(
                len(r.get('results', [])) for r in results if isinstance(r, dict)
            )
        return response


class RerankConceptsListView(CapacityLimitMixin, BaseAPIView):
    is_searchable = False
    serializer_class = ConceptListSerializer
    permission_classes = (IsAuthenticated, CanUseMapper)

    def post(self, request, **kwargs):  # pylint: disable=unused-argument,too-many-return-statements
        user = self.request.user
        rows = self.request.data.get('rows', [])
        name_key = self.request.data.get('name_key', None) or 'display_name'
        # Rows may carry `synonyms` (strings) or `names` (concept name objects), as oclmap sends.
        synonyms_key = self.request.data.get('synonyms_key', None) or ['synonyms', 'names']
        text = self.request.data.get('q', None)
        score_key = self.request.data.get('score_key', None)
        encoder_model = self.request.data.get('encoder_model', None)
        if encoder_model and encoder_model != settings.ENCODER_MODEL_NAME and not user.is_core_group:
            return Response(
                {'detail': 'You do not have permission to request for custom encoder models.'},
                status=status.HTTP_403_FORBIDDEN
            )

        if not isinstance(rows, list) or not rows:
            return Response(
                {'detail': 'Invalid or missing "rows" in request body.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if not text:
            return Response(
                {'detail': 'Missing "q" in request body.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        with self.capacity_gate(request, endpoint=ENDPOINT_RERANK, rows=len(rows)) as gate:
            if gate.refused:
                return gate.get_refusal_response()
            try:
                reranker = Reranker(model_name=encoder_model)
                results = reranker.rerank(
                    hits=rows, name_key=name_key, txt=text, score_key=score_key, order_results=True,
                    synonyms_key=synonyms_key)
                return Response(results)
            except RerankerUnavailable:
                return Response(
                    {'detail': 'Reranking is unavailable right now. Please try again shortly.'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE, headers={'Retry-After': '30'})
            except (ValueError, RuntimeError, OSError) as e:
                return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                ERRBIT_LOGGER.log(e)
                return Response(
                    {'detail': 'An error occurred while processing the rerank request.'},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR)
