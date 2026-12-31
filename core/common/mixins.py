import logging
from copy import deepcopy
from math import ceil
from urllib import parse
from urllib.parse import urlencode

from celery.states import SUCCESS
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction, models, connection, OperationalError
from django.db.models import Q, F, QuerySet, prefetch_related_objects, Exists, OuterRef
from django.http import HttpResponseForbidden, Http404
from django.shortcuts import redirect
from django.urls import resolve, Resolver404
from django.utils.functional import cached_property
from elasticsearch.helpers import BulkIndexError
from ocldev.checksum import Checksum
from psycopg2.errorcodes import QUERY_CANCELED
from pydash import compact, get
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.mixins import ListModelMixin, CreateModelMixin
from rest_framework.permissions import IsAuthenticated, SAFE_METHODS
from rest_framework.response import Response

from core.common.constants import HEAD, ACCESS_TYPE_NONE, INCLUDE_FACETS, \
    LIST_DEFAULT_LIMIT, HTTP_COMPRESS_HEADER, CSV_DEFAULT_LIMIT, FACETS_ONLY, INCLUDE_RETIRED_PARAM, \
    SEARCH_STATS_ONLY, INCLUDE_SEARCH_STATS, UPDATED_BY_USERNAME_PARAM, CHECKSUM_STANDARD_HEADER, \
    CHECKSUM_SMART_HEADER, SEARCH_LATEST_REPO_VERSION, SAME_STANDARD_CHECKSUM_ERROR, ACCESS_TYPE_VIEW, \
    INCLUDE_PARENT_CONCEPTS, INCLUDE_CHILD_CONCEPTS, INCLUDE_PARENT_CONCEPT_URLS, INCLUDE_CHILD_CONCEPT_URLS, \
    INCLUDE_HIERARCHY_PATH, INCLUDE_SUMMARY, INDEX_BATCH_SIZE, MAX_ROOTS_IN_QUERY, MAPPING_LOOKUP_CONCEPTS, \
    MAPPING_LOOKUP_FROM_CONCEPT, MAPPING_LOOKUP_TO_CONCEPT, MAPPING_LOOKUP_SOURCES, MAPPING_LOOKUP_FROM_SOURCE, \
    MAPPING_LOOKUP_TO_SOURCE
from core.common.es import ESScript
from core.common.permissions import HasPrivateAccess, HasOwnership, CanViewConceptDictionary, \
    CanViewConceptDictionaryVersion, CanEditConceptDictionary
from .checksums import ChecksumModel
from .exceptions import Http403, UnpaginatedListLimitReached
from .utils import write_csv_to_s3, get_query_params_from_url_string, compact_dict_by_values, \
    to_owner_uri, parse_updated_since_param, get_export_service, to_int, get_truthy_values, generate_temp_version, \
    canonical_url_to_url_and_version, decode_string, to_parent_kwargs_from_uri, to_snake_case, chunks
from ..concepts.constants import PERSIST_CLONE_ERROR
from ..toggles.models import Toggle

logger = logging.getLogger('oclapi')
TRUTHY = get_truthy_values()
PER_REQUESTER_LIST_PARAMS = (
    INCLUDE_PARENT_CONCEPTS, INCLUDE_CHILD_CONCEPTS, INCLUDE_PARENT_CONCEPT_URLS, INCLUDE_CHILD_CONCEPT_URLS,
    INCLUDE_HIERARCHY_PATH, INCLUDE_SUMMARY, MAPPING_LOOKUP_CONCEPTS, MAPPING_LOOKUP_FROM_CONCEPT,
    MAPPING_LOOKUP_TO_CONCEPT, MAPPING_LOOKUP_SOURCES, MAPPING_LOOKUP_FROM_SOURCE, MAPPING_LOOKUP_TO_SOURCE)
MAX_UNPAGINATED_RESULTS = 1000  # `Compress` lists; above this, users.list_unpaginated (ocl_online#230)
FACETS_CACHE_SUFFIX = '#for-anyone'  # a facetsOnly answer's cache key ends with it


class CustomPaginator:
    def __init__(  # pylint: disable=too-many-arguments
            self, request, total_count, queryset, page_size, is_sliced=False, max_score=None, search_scores=None,
            highlights=None, page_by_ids=False
    ):
        self.request = request
        self.queryset = queryset
        self.total = total_count or (
            self.queryset.count() if isinstance(self.queryset, QuerySet) else len(self.queryset))
        self.page_size = int(page_size)
        self.page_number = to_int(request.GET.get('page', '1'), 1)
        if not is_sliced:
            bottom = (self.page_number - 1) * self.page_size
            top = bottom + self.page_size
            top = min(top, self.total)
            if page_by_ids and isinstance(self.queryset, QuerySet):
                # select the page's ids first, so joins (select_related) run for the page's rows only,
                # not for every row a deep page's OFFSET skips
                self.queryset = self.queryset.filter(id__in=self.queryset.values('id')[bottom:top])
            else:
                self.queryset = self.queryset[bottom:top]
        if isinstance(self.queryset, QuerySet):
            self.queryset.count = None
        self.paginator = Paginator(self.queryset, self.page_size)
        self.page_object = self.paginator.get_page(self.page_number)
        self.page_count = ceil(int(self.total_count) / int(self.page_size))
        self.max_score = max_score
        self.search_scores = search_scores or {}
        self.highlights = highlights or {}

    @property
    def current_page_number(self):
        return self.page_number

    @property
    def current_page_results(self):
        results = self.page_object.object_list
        if self.search_scores or self.max_score or self.highlights:
            for result in results:
                result._score = self.search_scores.get(result.id)  # pylint: disable=protected-access
                result._highlight = self.highlights.get(result.id)  # pylint: disable=protected-access
                if result._score and self.max_score:  # pylint: disable=protected-access
                    result._confidence = f"{round((result._score / self.max_score) * 100, 2)}%"  # pylint: disable=protected-access
        return results

    @cached_property
    def total_count(self):
        return self.total

    def __get_query_params(self):
        return self.request.GET.copy()

    def __get_full_url(self):
        return self.request.build_absolute_uri('?')

    def get_next_page_url(self):
        query_params = self.__get_query_params()
        query_params['page'] = str(self.current_page_number + 1)
        return self.__get_full_url() + '?' + query_params.urlencode()

    def get_current_page_url(self):
        query_params = self.__get_query_params()
        query_params['page'] = str(self.current_page_number)
        return self.__get_full_url() + '?' + query_params.urlencode()

    def get_previous_page_url(self):
        query_params = self.__get_query_params()
        query_params['page'] = str(self.current_page_number - 1)
        return self.__get_full_url() + '?' + query_params.urlencode()

    def has_next(self):
        return self.page_number < self.page_count

    def has_previous(self):
        return self.page_number > 1

    @property
    def headers(self):
        headers = {
            'num_found': self.total_count,
            'num_returned': len(self.current_page_results),
            'pages': self.page_count,
            'page_number': self.page_number
        }
        if self.has_next():
            headers['next'] = self.get_next_page_url()
        if self.has_previous():
            headers['previous'] = self.get_previous_page_url()
        standard, smart = self.checksums
        if standard is not None:
            headers[CHECKSUM_STANDARD_HEADER] = standard
        if smart is not None:
            headers[CHECKSUM_SMART_HEADER] = smart
        return headers

    @property
    def checksums(self):
        standard, smart = [], []
        if get(self.current_page_results, '0.checksums.standard'):
            for result in self.current_page_results:
                standard.append(get(result.checksums, 'standard'))
                smart.append(get(result.checksums, 'smart'))
        standard = compact(standard)
        smart = compact(smart)
        standard = Checksum(None, standard).generate() if len(standard) > 1 else get(standard, '0')
        smart = Checksum(None, smart).generate() if len(smart) > 1 else get(smart, '0')
        return standard, smart


class ListWithHeadersMixin(ListModelMixin):
    allow_csv_export = True
    default_filters = {}
    object_list = None
    _max_score = None
    _scores = None
    _highlights = None
    limit = LIST_DEFAULT_LIMIT
    document_model = None

    def head(self, request, **kwargs):  # pylint: disable=unused-argument
        queryset = self.filter_queryset()
        res = Response()
        total_count = get(self, 'total_count')
        res['num_found'] = total_count or (len(queryset) if isinstance(queryset, list) else queryset.count())
        return res

    def __get_cached_data_if_any(self, request):
        base_path = request.get_full_path()
        params = request.query_params.copy()
        params.pop('verbose', None)
        query_string = urlencode(params, doseq=True)
        parent = self.parent_resource

        key_body, key_headers = parent.get_concepts_cache_keys() if '/concepts' in base_path else (
            parent.get_mappings_cache_keys())
        if query_string:
            key_body += '?' + query_string
            key_headers += '?' + query_string
        if self.only_facets():  # get_facets(for_requester=False)'s, not the answers cached before as one requester's
            key_body += FACETS_CACHE_SUFFIX
            key_headers += FACETS_CACHE_SUFFIX

        return key_body, cache.get(key_body) or None, key_headers, cache.get(key_headers) or None

    def __can_cache(self):
        # facets/search-stats are header driven and change the response shape, but are not part of the cache key;
        # hierarchy concepts, URLs, paths, summary counts and mapping lookups are per requester, so they can't be shared
        # so are collection facets, which match through the collection versions the requester can view
        params = self.request.query_params
        collection_facets = get(self, 'collection_facets', ())
        return (self.is_repo_version_children_request_without_any_search() and
                not self.should_include_facets() and not self.should_include_search_stats() and
                all(params.get(param) not in TRUTHY for param in PER_REQUESTER_LIST_PARAMS) and
                not any(to_snake_case(param) in collection_facets for param in params) and
                bool(get(self, 'parent_resource.is_latest_version') or get(self, 'parent_resource.released')))

    @staticmethod
    def count_repo_version_members(through_qs, filters, prefix, stored_count=None):
        """
        A source version's member count for its list. Unfiltered, the version's stored count, so the list doesn't count
        through the join; with any filter, or before the version is counted, through the join, as the list filters it.
        A stored 0 is counted through the join too: a wrong 0 would otherwise end the list after its first page.
        """
        retired = f'{prefix}__retired'
        if stored_count and filters == {retired: False}:
            return stored_count
        if retired in filters:  # filters will have it false to exclude
            return through_qs.filter(**{retired: False, f'{prefix}__is_active': True}).count()
        return through_qs.count()

    # where a list's concepts and mappings embed others: a concept its mappings and hierarchy, a mapping its concepts
    EMBEDDED_RESOURCE_FIELDS = ('mappings', 'parent_concepts', 'child_concepts', 'from_concept', 'to_concept')

    def get_requester_labels(self, data):
        """
        A cached page as this requester sees it: the latest_source_version of each concept and mapping on it, embedded
        ones too (EMBEDDED_RESOURCE_FIELDS), names only a version the requester can view, so it's read again for them,
        in one query. One whose kind or uuid isn't known names none. A concept's verified_source_version too, in one
        more query when some concept on the page is verified (`verified` itself is the same for every requester), and
        the concept names its mappings look up (label_linked_names).
        """
        from core.concepts.models import Concept
        from core.mappings.models import Mapping
        models_by_kind = {Concept.OBJECT_TYPE: Concept, Mapping.OBJECT_TYPE: Mapping}
        labelled = {}
        verified = []
        mappings = []

        def collect(items):
            for item in items if isinstance(items, list) else [items]:
                if not isinstance(item, dict):
                    continue
                if 'verified_source_version' in item and item.get('type') == Concept.OBJECT_TYPE:
                    verified.append(item)
                if item.get('type') == Mapping.OBJECT_TYPE:
                    mappings.append(item)
                if 'latest_source_version' in item:
                    kind = item.get('type') if item.get('type') in models_by_kind else None
                    labelled.setdefault(kind, []).append(item)
                for field in self.EMBEDDED_RESOURCE_FIELDS:
                    collect(item.get(field))
        collect(data)
        names = SourceChildMixin.get_latest_source_version_names({
            models_by_kind[kind]: {to_int(item.get('uuid'), None) for item in items} - {None}
            for kind, items in labelled.items() if kind}, self.request.user)
        for kind, items in labelled.items():
            for item in items:
                item['latest_source_version'] = names.get((kind, to_int(item.get('uuid'), None)))
        self.label_verified_source_versions(verified)
        self.label_linked_names(mappings)
        return data

    # the fields of a listed mapping that hold a name it looks up, and the concept each is of
    LINKED_NAME_FIELDS = {
        'from_concept_name_resolved': 'from_concept', 'to_concept_name_resolved': 'to_concept',
        'cascade_target_concept_name': 'to_concept'}

    def label_linked_names(self, items):
        """
        The concept names cached mappings look up, only those this requester can view now: two queries for the page, and
        the names themselves only where it was cached for someone who couldn't view them.
        """
        from core.mappings.models import Mapping
        items = [item for item in items if any(field in item for field in self.LINKED_NAME_FIELDS)]
        if not items:
            return
        keys = {id(item): to_int(item.get('uuid'), None) or item.get('version_url') for item in items}  # brief: no uuid
        rows = list(Mapping.objects.filter(
            Q(id__in={key for key in keys.values() if isinstance(key, int)}) |
            Q(uri__in={key for key in keys.values() if isinstance(key, str)})
        ).select_related('from_concept', 'to_concept'))
        Mapping.load_viewable_links(rows, self.request.user)
        rows_by_key = {**{row.id: row for row in rows}, **{row.uri: row for row in rows}}
        unnamed = []
        for item in items:
            row = rows_by_key.get(keys[id(item)])
            for field in item.keys() & self.LINKED_NAME_FIELDS.keys():
                link = self.LINKED_NAME_FIELDS[field]
                if not row or not row.is_link_viewable(link):
                    item[field] = get(row, 'to_concept_name') if field == 'cascade_target_concept_name' else None
                elif not item[field]:
                    unnamed.append((item, field, row, link))
        prefetch_related_objects(
            [row for _, _, row, _ in unnamed],
            'from_concept__parent', 'to_concept__parent', 'from_concept__names', 'to_concept__names')
        for item, field, row, link in unnamed:
            item[field] = row.get_looked_up_name(link)

    def label_verified_source_versions(self, items):
        """Each cached concept's verified_source_version, as get_verified_source_version reads it for this requester"""
        from core.concepts.models import Concept
        rows = {row_id: Concept(id=row_id) for row_id in {
            to_int(item.get('uuid'), None) for item in items if item.get('verified')} - {None}}
        if rows:
            Concept.load_verified(list(rows.values()), self.request.user)
        for item in items:
            row = rows.get(to_int(item.get('uuid'), None)) if item.get('verified') else None
            item['verified_source_version'] = (
                row._verified_release_name if row else None)  # pylint: disable=protected-access

    def list(self, request, *args, **kwargs):
        """
        The list, with its queries bounded by LIST_QUERY_TIMEOUT_MS: a list that can't finish answers 503 instead of
        holding a worker. CSV exports, and lists already in a transaction (tests), run unbounded.
        """
        timeout = int(settings.LIST_QUERY_TIMEOUT_MS or 0)
        if (not timeout or connection.vendor != 'postgresql' or connection.in_atomic_block or
                (self.allow_csv_export and request.query_params.get('csv', False))):
            return self._list(request)
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute('SET LOCAL statement_timeout = %s', [timeout])
                return self._list(request)
        except OperationalError as ex:
            if getattr(ex.__cause__, 'pgcode', None) != QUERY_CANCELED:
                raise
            logger.warning('List query cancelled after %sms: %s', timeout, request.get_full_path())
            return Response(
                {'detail': 'This list took too long to load. Narrow it with a search (q), a filter, or a repository.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE)

    def _list(self, request):  # pylint:disable=too-many-locals,too-many-branches,too-many-statements
        cache_key_body = None
        cache_key_headers = None
        data = None
        headers = {}
        sorted_list = []
        query_params = request.query_params.dict()
        is_csv = self.allow_csv_export and query_params.get('csv', False)

        if not is_csv and request.method == 'GET' and self.__can_cache():
            cache_key_body, data, cache_key_headers, headers = self.__get_cached_data_if_any(request)
            if self.request.query_params.get('_force_cache_clear') in TRUTHY:
                data = None
            if data and self.only_facets():  # cached as anyone sees them, so as this requester sees them
                return Response({'facets': {'fields': self.get_requester_facets(data['facets']['fields'])}})
            if data:  # cached as whoever asked first sees it
                data = self.get_requester_labels(data)

        if not data:
            search_string = query_params.get('type', None)
            search_term = query_params.get('q', None)
            # q alone takes the search path only where it's an Elasticsearch search; other lists apply it themselves
            is_csv_search = is_csv and bool(search_string or (search_term and get(self, 'is_searchable', False)))
            if is_csv and not is_csv_search:
                return self.get_csv(request)

            if self.only_facets():
                data = {'facets': {'fields': self.get_facets(for_requester=False)}}  # the same for everyone
                if cache_key_body is not None:
                    timeout = 60 * 60 * 24  # 1 day
                    cache.set(cache_key_body, data, timeout=timeout)
                    cache.set(cache_key_headers, headers, timeout=timeout)
                return Response({'facets': {'fields': self.get_requester_facets(data['facets']['fields'])}})
            # stats only where a search runs: anywhere else, the list answers as it would without searchStatsOnly
            if self.only_search_stats() and search_term and get(self, 'is_searchable', False) and \
                    self.should_perform_es_search():
                return Response(
                    self.get_search_stats(
                        get(self, '_source_versions', []), get(self, '_extra_filters', None)))

            if self.object_list is None:
                self.object_list = self.filter_queryset()

            if is_csv_search:  # the search's hits; none gives an empty export where the document's model is known
                ids = list(self.get_object_ids())
                klass = get(self, 'document_model.Django.model') if not ids else None
                klass = klass or type(self.object_list[0])
                return self.get_csv(request, klass.objects.filter(id__in=ids))

            # Skip pagination if compressed results are requested
            compress = self.should_compress()

            sorted_list = self.object_list

            headers = {}
            results = sorted_list
            paginator = None

            if not compress:
                self.limit = to_int(self.limit, LIST_DEFAULT_LIMIT)
                if not self.limit or int(self.limit) == 0 or int(self.limit) > 1000:
                    if self.is_brief() and self.is_checksums() and self.kwargs.get('source') and get(
                            self, 'model.__name__') in ['Concept', 'Mapping']:
                        self.limit = 20000  # for checksums
                    else:
                        self.limit = LIST_DEFAULT_LIMIT
                paginator = CustomPaginator(
                    request=request, queryset=sorted_list, page_size=self.limit, total_count=self.total_count,
                    is_sliced=self.is_sliced(), max_score=get(self, '_max_score'),
                    search_scores=get(self, '_scores'), highlights=get(self, '_highlights'),
                    page_by_ids=self.should_page_by_ids()
                )
                headers = paginator.headers
                results = paginator.current_page_results
            data = self.serialize_list(results, paginator)
            if cache_key_body is not None:
                timeout = 60 * 60 * 24  # 1 day
                cache.set(cache_key_body, data, timeout=timeout)
                cache.set(cache_key_headers, headers, timeout=timeout)

        response = Response(data)
        if headers:
            for key, value in headers.items():
                response[key] = value
        if not headers and not self.only_facets():
            response['num_found'] = len(sorted_list)
        return response

    def should_page_by_ids(self):  # see CustomPaginator
        return False

    def serialize_list(self, results, paginator=None):
        result_dict = self.get_serializer(results, many=True).data
        if self.should_include_facets():
            data = {
                'results': result_dict,
                'facets': {'fields': self.get_facets()}
            }
        elif self.should_include_search_stats() and self.should_perform_es_search():
            data = {
                'results': result_dict,
                'search_stats': self.get_search_stats(self._source_versions, self._extra_filters)
            }
        elif hasattr(self.__class__, 'bundle_response'):
            data = self.bundle_response(result_dict, paginator)
        else:
            data = result_dict
        return data

    def should_include_facets(self):
        return self.request.META.get(INCLUDE_FACETS, False) in TRUTHY

    def is_latest_repo_search_header_present(self):
        return self.request.META.get(SEARCH_LATEST_REPO_VERSION, False) in TRUTHY

    def should_include_search_stats(self):
        return self.request.META.get(INCLUDE_SEARCH_STATS, False) in TRUTHY

    def only_facets(self):
        return self.request.query_params.get(FACETS_ONLY, False) in TRUTHY

    def only_search_stats(self):
        return self.request.query_params.get(SEARCH_STATS_ONLY, False) in TRUTHY

    def should_compress(self):
        """
        `Compress: true` returns the whole list, unpaginated (a zip). Anyone may, for up to MAX_UNPAGINATED_RESULTS
        results (a capped list: settings.LIST_MAX_LIMIT); bigger lists need `users.list_unpaginated`.
        """
        if self.request.META.get(HTTP_COMPRESS_HEADER, False) not in TRUTHY:
            return False
        if self.can_list_unpaginated():
            return True
        total = self.total_count or (
            self.object_list.count() if isinstance(self.object_list, QuerySet) else len(self.object_list))
        max_results = settings.LIST_MAX_LIMIT if get(self, 'is_page_size_capped') else MAX_UNPAGINATED_RESULTS
        if total > max_results:
            raise UnpaginatedListLimitReached(max_results, total)
        return True

    def get_object_ids(self):
        self.object_list.limit_iter = False
        return map(lambda o: o.id, self.object_list[0:100])

    def get_csv(self, request, queryset=None):
        """
        Builds the CSV from the view's own queryset, so the view's access checks apply, and stores it in a folder
        of the requester's own: one requester's export is never served to another.
        """
        try:
            path = request.__dict__.get('_request').path
            filename = '_'.join(compact(path.split('/'))).replace('.', '_')
            kwargs = {
                'filename': filename,
            }
        except Exception:  # pylint: disable=broad-except
            kwargs = {}

        if queryset is None:
            queryset = self.get_queryset()[0:CSV_DEFAULT_LIMIT]
        data = self.get_csv_rows(queryset) if hasattr(self, 'get_csv_rows') else queryset.values()
        if hasattr(self, 'get_csv_field_serializers'):
            kwargs['field_serializer_map'] = self.get_csv_field_serializers()
        if hasattr(self, 'get_csv_headers'):
            kwargs['headers'] = self.get_csv_headers()
        requester = request.user.id if request.user.is_authenticated else 'anonymous'
        url = write_csv_to_s3(data, requester, **kwargs)

        return Response({'url': url}, status=200)


class PathWalkerMixin:
    """
    A Mixin with methods that help resolve a resource path to a resource object
    """
    path_info = None
    is_parent_lookup = False  # this view is only finding the parent of what the request is for

    @staticmethod
    def get_parent_in_path(path_info, levels=1):
        last_index = len(path_info) - 1
        last_slash = path_info.rindex('/')
        if last_slash == last_index:
            last_slash = path_info.rindex('/', 0, last_index)
        path_info = path_info[0:last_slash+1]
        if levels > 1:
            i = 1
            while i < levels:
                last_index = len(path_info) - 1
                last_slash = path_info.rindex('/', 0, last_index)
                path_info = path_info[0:last_slash+1]
                i += 1
        return path_info

    @staticmethod
    def get_object_for_path(path_info, request):
        callback, _, callback_kwargs = resolve(path_info)
        view = callback.cls(request=request, kwargs=callback_kwargs, is_parent_lookup=True)
        view.initialize(request, path_info, **callback_kwargs)
        return view.get_object()


class SubResourceMixin(PathWalkerMixin):
    """
    Base view for a sub-resource.
    Includes a post-initialize step that determines the parent resource,
    and a get_queryset method that applies the appropriate permissions and filtering.
    """
    user = None
    userprofile = None
    user_is_self = False
    parent_path_info = None
    parent_resource = None

    def initialize(self, request, path_info_segment):
        self.user = request.user
        self.userprofile = self.user
        self.parent_resource = self.userprofile
        if self.user_is_self:
            self.userprofile = self.user
            self.parent_resource = self.userprofile
        else:
            levels = self.get_level()
            self.parent_path_info = self.get_parent_in_path(path_info_segment, levels=levels)
            self.parent_resource = None
            if self.parent_path_info and self.parent_path_info != '/':
                self.parent_resource = self.get_object_for_path(self.parent_path_info, request)

    def get_level(self):
        levels = 1 if isinstance(self, (ListModelMixin, CreateModelMixin)) else 2
        return levels


class ConceptDictionaryMixin(SubResourceMixin):
    permission_classes = (HasPrivateAccess,)

    def check_for_match_algorithms(self, instance=None):
        match_algorithms = self.request.data.get('match_algorithms', [])
        if match_algorithms and not self.request.user.is_staff:
            if instance and instance.__class__.__name__ == 'Source' and (
                sorted(match_algorithms or []) != sorted(instance.match_algorithms or [])
            ):
                raise Http403('You do not have permissions update a repo with semantic match algorithm.')

            from core.sources.models import Source
            if not instance and Source.SEMANTIC_MATCH_ALGORITHM in match_algorithms:
                raise Http403('You do not have permissions create a repo with semantic match algorithm.')


class ConceptDictionaryCreateMixin(ConceptDictionaryMixin):
    """
    Concrete view for creating a model instance.
    """
    def post(self, request, **kwargs):
        self.set_parent_resource()
        return self.create(request, **kwargs)

    def set_parent_resource(self):
        from core.orgs.models import Organization
        from core.users.models import UserProfile
        org = self.kwargs.get('org', None)
        user = self.kwargs.get('user', None)
        # self.user_is_self isn't set yet when this runs from a permission class
        # (BaseAPIView.initial() sets it from self.kwargs['user_is_self'] only after
        # check_permissions() has already run) - read the raw kwarg too so the
        # /user/<sub-resource>/ shortcut routes resolve their parent at permission-check
        # time, not just from create().
        if not user and (self.user_is_self or self.kwargs.get('user_is_self')):
            user = self.request.user.username
        parent_resource = None
        if org:
            parent_resource = Organization.objects.filter(mnemonic=org).first()
        if user:
            parent_resource = UserProfile.objects.filter(username=user).first()

        self.kwargs['parent_resource'] = self.parent_resource = parent_resource

    def set_owner_from_parent(self, data, key_suffix='', reject_conflict=True):
        """The URL parent is the only owner. A body owner naming anyone else raises a 400 (or is dropped
        if reject_conflict is False); an omitted or matching one is accepted."""
        parent_type = self.parent_resource.resource_type.lower()
        for key in ('organization', 'user', 'organization_id', 'user_id'):
            value = data.pop(key, None)
            is_parent = key.split('_', maxsplit=1)[0] == parent_type and str(value) == str(self.parent_resource.id)
            if reject_conflict and value not in (None, '') and not is_parent:
                raise DRFValidationError({key: ['Owner must be the one in the URL.']})
        data[parent_type + key_suffix] = self.parent_resource.id
        return data

    def create(self, request, **kwargs):  # pylint: disable=unused-argument
        if not self.parent_resource:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)
        permission = HasOwnership()
        if not permission.has_object_permission(request, self, self.parent_resource):
            return Response(status=status.HTTP_403_FORBIDDEN)

        self.check_for_match_algorithms()

        data = request.data.copy()
        supported_locales = data.pop('supported_locales', '')
        if isinstance(supported_locales, str):
            supported_locales = compact(supported_locales.split(','))

        data = self.set_owner_from_parent({
            'mnemonic': data.get('id'), 'supported_locales': supported_locales, 'version': HEAD, **data
        })

        serializer = self.get_serializer(data=data)
        if serializer.is_valid():
            instance = serializer.save(force_insert=True)
            if serializer.is_valid():
                headers = self.get_success_headers(serializer.data)
                serializer = self.get_detail_serializer(instance)
                return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @staticmethod
    def get_success_headers(data):
        try:
            return {'Location': data['url']}
        except (TypeError, KeyError):
            return {}


class ConceptDictionaryUpdateMixin(ConceptDictionaryMixin):
    """
    Concrete view for updating a model instance.
    """
    def put(self, request, **kwargs):  # pylint: disable=unused-argument
        super().initialize(request, request.path_info)
        return self.update(request)

    def patch(self, request, **kwargs):  # pylint: disable=unused-argument
        super().initialize(request, request.path_info)
        return self.update(request)

    def update(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        if not self.parent_resource:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        self.object = self.get_object()
        self.check_for_match_algorithms(self.object)
        save_kwargs = {'force_update': True, 'parent_resource': self.parent_resource}
        success_status_code = status.HTTP_200_OK

        supported_locales = request.data.pop('supported_locales', '')
        if isinstance(supported_locales, str):
            supported_locales = compact(supported_locales.split(','))

        request.data['supported_locales'] = supported_locales
        serializer = self.get_serializer(self.object, data=request.data, partial=True)

        if serializer.is_valid():
            self.object = serializer.save(**save_kwargs)
            if serializer.is_valid():
                if not getattr(serializer, 'saved_verification_only', False):  # FHIR serializers have no such write
                    self.object.get_checksums(recalculate=True)
                serializer = self.get_detail_serializer(self.object)
                if get(self.object, '_public_access_task'):
                    success_status_code = status.HTTP_202_ACCEPTED
                return Response(serializer.data, status=success_status_code)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class SourceContainerMixin:
    def find_repo_by_canonical_url(self, canonical_url):
        """This owner's lowest-id repository row with the canonical URL, a Source before a Collection; `url|version`
        names a version."""
        url, version = canonical_url_to_url_and_version(canonical_url)
        queryset = self.source_set.filter(canonical_url=url)
        if not queryset.exists():
            queryset = self.collection_set.filter(canonical_url=url)
        if version:
            queryset = queryset.filter(version=decode_string(version))
        return queryset.first()

    @staticmethod
    def get_object_from_namespace(namespace):
        if not namespace or namespace == '/':
            return None

        klass = None
        if '/orgs/' in namespace:
            from core.orgs.models import Organization
            klass = Organization
        elif '/users/' in namespace:
            from core.users.models import UserProfile
            klass = UserProfile
        if klass:
            return klass.objects.filter(uri=namespace).first()

        return None

    @property
    def bookmarks_count(self):
        return self.pins.count()

    @property
    def sources(self):
        return self.source_set.filter(version=HEAD)

    @property
    def collections(self):
        return self.collection_set.filter(version=HEAD)

    @property
    def all_sources_count(self):
        return self.sources.count()

    @property
    def all_collections_count(self):
        return self.collections.count()

    @property
    def public_sources(self):
        return self.sources.exclude(public_access=ACCESS_TYPE_NONE).count()

    @property
    def public_collections(self):
        return self.collections.exclude(public_access=ACCESS_TYPE_NONE).count()

    @property
    def sources_url(self):
        return self.uri + 'sources/'

    @property
    def collections_url(self):
        return self.uri + 'collections/'

    def get_repo_events_criteria(self, private=False):
        sources = self.source_set.filter(is_active=True)
        collections = self.collection_set.filter(is_active=True)

        if not private:
            sources = sources.filter(public_access=ACCESS_TYPE_VIEW)
            collections = collections.filter(public_access=ACCESS_TYPE_VIEW)

        source_uris = sources.values_list('uri', flat=True)
        collection_uris = collections.values_list('uri', flat=True)

        return Q(referenced_object_url__in=[*source_uris, *collection_uris])

    def get_repo_events(self, private=False):
        from core.events.models import Event
        criteria = self.get_repo_events_criteria(private)
        queryset = Event.objects.filter(criteria)
        return queryset if private else queryset.filter(public=True)


class SourceChildMixin(ChecksumModel):
    external_id = models.TextField(null=True, blank=True)
    comment = models.TextField(null=True, blank=True)
    retire_reason = models.TextField(null=True, blank=True)
    versioned_object = models.ForeignKey(
        'self', related_name='versions_set', null=True, blank=True, on_delete=models.CASCADE
    )
    _counted = models.BooleanField(default=True, null=True, blank=True)
    _index = models.BooleanField(default=True)

    ISOLATED_VERSION_DEFAULTS = {'extras': {}, 'retired': False}

    def delete(self, *args, **kwargs):  # pylint: disable=arguments-differ
        from core.collections.models import Expansion
        # the cascade takes the membership rows (a versioned object's, its versions' too), so expansions go first
        rows = self.__class__.objects.filter(versioned_object_id=self.id) if self.is_versioned_object else [self]
        row_ids = [self.id, *[row.id for row in rows]]
        after_delete = Expansion.before_members_delete(f'{self.__class__.__name__.lower()}s', row_ids)
        recount = self.recount_source_versions_after_delete(row_ids)
        result = super().delete(*args, **kwargs)
        after_delete()
        recount()
        return result

    @classmethod
    def recount_source_versions_after_delete(cls, ids):
        """
        Read before rows are deleted: the source versions holding them, HEAD aside (its caller recounts it). Returns
        what recounts those versions once the rows are gone, since the cascade takes their membership rows.
        """
        resources = f'{cls.__name__.lower()}s'
        versions = list(cls._meta.get_field('sources').related_model.objects.filter(
            **{f'{resources}__id__in': ids}).exclude(version=HEAD).distinct())
        return lambda: [getattr(version, f'update_{resources}_count')() for version in versions]

    # relations the list serializers read on every row, prefetched once per page by load_list_fields
    LIST_PREFETCHES = ()
    # relations named like the serializer field that reads them; prefetched by load_list_fields when it's serialized
    FIELD_PREFETCHES = ()
    # serializer fields that read latest_source_version
    LATEST_SOURCE_VERSION_FIELDS = ('latest_source_version', )

    class Meta:
        abstract = True

    @classmethod
    def load_list_fields(cls, instances, fields, collection=None, user=None):
        """Loads, for a whole page at once, what the serialized fields would otherwise query row by row."""
        fields = set(fields)
        prefetch_related_objects(instances, *cls.LIST_PREFETCHES, *fields.intersection(cls.FIELD_PREFETCHES))
        loaders = {
            'version_url': cls.load_latest_version_uris,
            'previous_version_url': cls.load_previous_version_uris,
        }
        for field, loader in loaders.items():
            if field in fields:
                loader(instances)
        if 'source_versions' in fields:
            cls.load_source_versions(instances, user)
        if 'collection_versions' in fields:
            cls.load_collection_versions(instances, user)
        if fields & {'verified', 'verified_source_version'}:
            cls.load_verified(instances, user)

        reads_latest_source_version = fields & set(cls.LATEST_SOURCE_VERSION_FIELDS)
        if collection:  # there latest_source_version shows the collection's resolved version instead
            reads_latest_source_version.discard('latest_source_version')
            if fields & {'references', 'latest_source_version'}:
                cls.load_collection_references(instances, collection)
            if 'latest_source_version' in fields:
                cls.load_collection_source_versions(instances, collection, user)
        if reads_latest_source_version:
            cls.load_latest_source_versions(instances, user)

    @classmethod
    def load_latest_version_uris(cls, instances):
        """Sets each HEAD row's _latest_version_uri (version_url) from one query for the page."""
        heads = [instance.id for instance in instances if instance.is_versioned_object]
        latest_version_uris = dict(cls.objects.filter(
            versioned_object_id__in=heads, is_active=True, is_latest_version=True
        ).exclude(id=F('versioned_object_id')).order_by('versioned_object_id', '-created_at').distinct(
            'versioned_object_id').values_list('versioned_object_id', 'uri'))
        for instance in instances:
            instance._latest_version_uri = latest_version_uris.get(instance.id)  # pylint: disable=protected-access

    @classmethod
    def load_source_versions(cls, instances, user):
        """Sets each row's _source_versions: the uris of the source versions holding it that the user can view."""
        key = f'{cls._meta.model_name}_id'
        rows = cls.sources.through.objects.filter(
            **{f'{key}__in': [instance.id for instance in instances]}).exclude(source__version=HEAD)
        criteria = cls.get_viewable_source_version_criteria(user)
        uris = {}
        for row_id, uri in (rows if criteria is None else rows.filter(criteria)).order_by(
                'source__created_at').values_list(key, 'source__uri'):
            uris.setdefault(row_id, []).append(uri)
        for instance in instances:
            instance._source_versions = uris.get(instance.id, [])  # pylint: disable=protected-access

    @classmethod
    def load_collection_versions(cls, instances, user):
        """Sets each row's _collection_versions: the uris of the user-viewable collection versions holding it."""
        key = f'{cls._meta.model_name}_id'
        uris = {}
        for row_id, uri in cls.filter_by_viewable_collection_version(cls.expansion_set.through.objects.filter(
                **{f'{key}__in': [instance.id for instance in instances]}
        ).exclude(expansion__collection_version__version=HEAD), user, 'expansion__').values_list(
                key, 'expansion__collection_version__uri'):
            uris.setdefault(row_id, set()).add(uri)
        for instance in instances:
            instance._collection_versions = sorted(uris.get(instance.id, ()))  # pylint: disable=protected-access

    @classmethod
    def load_verified(cls, instances, user=None):
        """
        Sets each row's _in_verified_release, whether the newest release holding it has a verification record, and
        _verified_release_name, that release's name if it has one and the user can view it, from one query for the
        page: is_verified_in_list only checks the rows that have a record.
        """
        key = f'{cls._meta.model_name}_id'
        criteria = cls.get_viewable_source_version_criteria(user)
        releases = {row_id: (verification, version, is_viewed) for row_id, verification, version, is_viewed in (
            cls.sources.through.objects.filter(
                **{f'{key}__in': [instance.id for instance in instances]},
                source__is_active=True, source__released=True, source__retired=False
            ).annotate(_viewable=models.Value(True) if criteria is None else models.ExpressionWrapper(
                criteria, output_field=models.BooleanField())
            ).order_by(key, '-source__created_at').distinct(key).values_list(
                key, 'source__verification', 'source__version', '_viewable'))}
        for instance in instances:
            verification, version, is_viewed = releases.get(instance.id, (None, None, False))
            instance._in_verified_release = bool(verification)  # pylint: disable=protected-access
            instance._verified_release_name = (  # pylint: disable=protected-access
                version if verification and is_viewed else None)

    @classmethod
    def load_latest_source_versions(cls, instances, user=None):
        """
        Sets each row's _latest_source_version, the latest source version holding it, HEAD aside, and
        _latest_source_version_name, the name of the latest of them the user can view (get_latest_source_version_name):
        two queries for the page, as for the version alone.
        """
        latest = cls.get_latest_source_versions({instance.id for instance in instances}, user)
        source_versions = cls._meta.get_field('sources').related_model.objects.in_bulk(
            {source_id for source_id, _ in latest.values()})
        for instance in instances:
            source_id, name = latest.get(instance.id, (None, None))
            instance._latest_source_version = source_versions.get(source_id)  # pylint: disable=protected-access
            instance._latest_source_version_name = name  # pylint: disable=protected-access

    @classmethod
    def get_latest_source_versions(cls, ids, user):
        """
        {id: (the latest source version holding that row, HEAD aside, the name of the latest the user can view)} of
        these rows, in one query (get_latest_source_versions_query).
        """
        latest = {}
        for _, row_id, is_viewed, source_id, version, created_at in cls.get_latest_source_versions_query(ids, user):
            latest_id, latest_at, name = latest.get(row_id, (None, None, None))
            if latest_at is None or created_at > latest_at:
                latest_id, latest_at = source_id, created_at
            latest[row_id] = (latest_id, latest_at, version if is_viewed else name)
        return {row_id: (source_id, name) for row_id, (source_id, _, name) in latest.items()}

    @staticmethod
    def get_latest_source_version_names(ids_by_model, user):
        """
        {(kind, id): the name of the latest source version holding that row that the user can view}, of these rows by
        model (Concept, Mapping), in one query.
        """
        queries = [model.get_latest_source_versions_query(ids, user) for model, ids in ids_by_model.items() if ids]
        return {
            (kind, row_id): version
            for kind, row_id, is_viewed, _, version, _ in (queries[0].union(*queries[1:], all=True) if queries else [])
            if is_viewed}

    @classmethod
    def get_latest_source_versions_query(cls, ids, user):
        """
        For each of these rows, the latest source version holding it, HEAD aside, that the user can view and the latest
        they can't: (kind, row id, whether they can view it, source version id, its name, when it was created).
        """
        key = f'{cls._meta.model_name}_id'
        criteria = cls.get_viewable_source_version_criteria(user)
        return cls.sources.through.objects.filter(**{f'{key}__in': ids}).exclude(source__version=HEAD).annotate(
            _kind=models.Value(cls.OBJECT_TYPE), _row=F(key), _viewable=models.Value(True) if criteria is None else (
                models.ExpressionWrapper(criteria, output_field=models.BooleanField())),
            _source=F('source_id'), _version=F('source__version'), _at=F('source__created_at')
        ).order_by('_row', '_viewable', '-_at').distinct('_row', '_viewable').values_list(
            '_kind', '_row', '_viewable', '_source', '_version', '_at')

    @classmethod
    def get_viewable_source_version_criteria(cls, user):
        """Rows of `sources`' through table naming a source version the user can view (has_view_access); None: all"""
        source_model = cls._meta.get_field('sources').related_model
        viewable = source_model.get_viewable_versions_criteria(user)
        return None if viewable is None else Q(source_id__in=source_model.objects.filter(viewable).values('id'))

    @classmethod
    def load_previous_version_uris(cls, instances):
        """Sets each row's _prev_version_uri, as prev_version_uri would query it, from one query for the page."""
        siblings = {}
        for row_id, versioned_object_id, created_at, uri in cls.objects.filter(
                versioned_object_id__in={instance.versioned_object_id for instance in instances}, is_active=True
        ).exclude(id=F('versioned_object_id')).values_list('id', 'versioned_object_id', 'created_at', 'uri'):
            siblings.setdefault(versioned_object_id, []).append((created_at, row_id, uri))
        for instance in instances:
            previous = [
                (created_at, uri) for created_at, row_id, uri in siblings.get(instance.versioned_object_id, [])
                if row_id != instance.id and created_at <= instance.created_at
            ]
            # pylint: disable=protected-access
            instance._prev_version_uri = max(previous, key=lambda version: version[0])[1] if previous else None

    @classmethod
    def load_collection_references(cls, instances, collection):
        """Sets each row's _collection_reference_ids: the ids of its references in that collection."""
        key = f'{cls._meta.model_name}_id'
        reference_ids = {}
        for row_id, reference_id in cls.references.through.objects.filter(
                **{f'{key}__in': [instance.id for instance in instances]}, reference__collection_id=collection.id
        ).order_by('reference_id').values_list(key, 'reference_id'):
            reference_ids.setdefault(row_id, []).append(reference_id)
        for instance in instances:
            instance._collection_reference_ids = reference_ids.get(instance.id, [])  # pylint: disable=protected-access

    def get_collection_reference_ids(self, collection):
        if hasattr(self, '_collection_reference_ids'):  # loaded for a whole page by load_list_fields
            return self._collection_reference_ids
        return list(self.collection_references(collection).order_by('id').values_list('id', flat=True))

    @classmethod
    def load_collection_source_versions(cls, instances, collection, user=None):
        """
        Sets each row's _collection_source_version: the newest source version holding it that the collection version's
        expansion recorded (else that its references resolved to), or None when that is HEAD, no source version or
        one the user can't view.
        """
        source_model = cls._meta.get_field('sources').related_model
        viewable = source_model.get_viewable_versions_criteria(user)
        expansion = collection.expansion
        if expansion:
            cls.load_expansion_source_versions(instances, expansion, viewable)
            return

        reference_ids = {instance.id: instance.get_collection_reference_ids(collection) for instance in instances}
        references = cls._meta.get_field('references').related_model.objects.in_bulk(
            {reference_id for ids in reference_ids.values() for reference_id in ids})

        resolved = {}
        for instance in instances:
            versions = compact(
                references[reference_id]._get_resolved_system_version(resolved)  # pylint: disable=protected-access
                for reference_id in reference_ids[instance.id]
            )
            instance.set_collection_source_version(versions)
        named = {get(instance, '_collection_source_version.id') for instance in instances} - {None}
        if viewable is not None and named:
            named -= set(source_model.objects.filter(viewable, id__in=named).values_list('id', flat=True))
            for instance in instances:
                if get(instance, '_collection_source_version.id') in named:
                    instance._collection_source_version = None  # pylint: disable=protected-access

    @classmethod
    def load_expansion_source_versions(cls, instances, expansion, viewable=None):  # pylint: disable=too-many-locals
        """
        The source versions holding each row: those the expansion is locked to, else recorded, else all of them; the
        newest is left out if `viewable` (get_viewable_versions_criteria's) doesn't admit it.
        """
        recorded_ids = {version.id for version in expansion.recorded_source_versions}
        locked_ids = {version.id for version in expansion.recorded_evaluated_source_versions}
        sources_field = cls._meta.get_field('sources')
        row_field = sources_field.m2m_field_name()
        holding = cls.sources.through.objects.filter(
            **{f'{row_field}_id__in': [instance.id for instance in instances]}
        ).values_list(f'{row_field}_id', 'source_id')
        source_ids_by_row = {}
        for row_id, source_id in holding:
            source_ids_by_row.setdefault(row_id, []).append(source_id)
        versions = sources_field.related_model.objects
        if viewable is not None:
            versions = versions.annotate(
                _viewable=models.ExpressionWrapper(viewable, output_field=models.BooleanField()))
        versions = versions.in_bulk(
            {source_id for source_ids in source_ids_by_row.values() for source_id in source_ids})
        for instance in instances:
            source_ids = [source_id for source_id in source_ids_by_row.get(instance.id, []) if source_id in versions]
            recorded = [source_id for source_id in source_ids if source_id in recorded_ids]
            locked = [source_id for source_id in recorded if source_id in locked_ids]
            instance.set_collection_source_version(
                [versions[source_id] for source_id in locked or recorded or source_ids])
            if not get(instance, '_collection_source_version._viewable', True):
                instance._collection_source_version = None  # pylint: disable=protected-access

    def set_collection_source_version(self, versions):
        newest = max(versions, key=lambda version: version.created_at, default=None)
        self._collection_source_version = None if get(newest, 'version') == HEAD else newest

    def calculate_uri(self):
        uri = self.parent.uri + self.resource_type.lower() + 's/' + str(self.mnemonic) + '/'
        if not self.is_head:
            uri += str(self.version) + '/'
        return uri

    @cached_property
    def is_in_latest_source_version(self):
        version = self._cached_latest_source_version
        return self.sources.filter(version=version.version).exists() if version else False

    @property
    def is_verified_in_list(self):
        """
        is_verified on a list page, where load_verified has read whether the newest release holding each row has a
        verification record: a row without one isn't verified, with no query; only the others are checked.
        """
        return getattr(self, '_in_verified_release', True) and self.is_verified

    def get_verified_source_version(self, user):
        """The name of the verified release this row is in (is_verified_in_list), if the user can view it, or None."""
        if not self.is_verified_in_list:
            return None
        if hasattr(self, '_verified_release_name'):  # loaded for the whole page by load_list_fields
            return self._verified_release_name
        release = self._cached_latest_source_version
        return release.version if release.has_view_access(user) else None

    @property
    def is_verified(self):
        """In its source's latest release, and that release has a verification record (ocl_issues#3027)"""
        version = self._cached_latest_source_version
        return bool(version and version.verification) and self.is_in_latest_source_version

    @property
    def latest_source_version(self):
        if hasattr(self, '_latest_source_version'):  # loaded for the whole page by load_list_fields
            return self._latest_source_version
        return self.sources.exclude(version=HEAD).order_by('-created_at').first()

    def get_latest_source_version_name(self, user):
        """The name of the latest source version holding this row that the user can view, or None."""
        if hasattr(self, '_latest_source_version_name'):  # loaded for the whole page by load_list_fields
            return self._latest_source_version_name
        return self.sources.model.get_viewable(self.sources.exclude(version=HEAD), user).order_by(
            '-created_at').values_list('version', flat=True).first()

    @cached_property
    def _cached_latest_source_version(self):
        return self.parent.get_latest_released_version()

    @classmethod
    def get_latest_flags_actions(cls, ids):
        """
        Scripted updates of what a new version changes in the documents of the versions it supersedes, as prepare() has
        it: is_latest_version, HEAD's place in source_version, and the fields get_latest_flags_fields() names. The rest
        of each document, vectors included, is left as it was indexed, and so are the releases in source_version, which
        another job may be appending to.
        """
        index_name = cls.get_search_document()()._index._name  # pylint: disable=protected-access
        field = f'{cls._meta.model_name}_id'
        in_head = set(cls.sources.through.objects.filter(
            **{f'{field}__in': ids, 'source__version': HEAD}).values_list(field, flat=True))
        instances = list(cls.objects.filter(id__in=ids))
        fields = cls.get_latest_flags_fields(instances)
        for instance in instances:
            yield {
                '_op_type': 'update', '_index': index_name, '_id': instance.id, 'retry_on_conflict': 3,
                'script': {'source': ESScript.LATEST_FLAGS_SCRIPT, 'params': {
                    'is_latest_version': instance.is_latest_version, 'in_head': instance.id in in_head,
                    'fields': fields.get(instance.id, {})
                }},
            }

    @staticmethod
    def get_latest_flags_fields(instances):  # pylint: disable=unused-argument
        """Other document fields that prepare() derives from whether a row is the latest version, by row id."""
        return {}

    @classmethod
    def index_latest_flags(cls, queryset):
        """
        Updates the latest-version fields in these rows' documents (get_latest_flags_actions), instead of reindexing
        (and re-embedding) them. Returns the ids of the rows with no document, which it leaves to the caller.
        """
        missing = set()
        cls.batch_index_partial_by_ids(
            queryset, cls.get_search_document(), cls.get_latest_flags_actions, refresh=False,
            on_bulk_error=lambda error: missing.update(cls.get_missing_ids_or_raise(error)))
        return missing

    @staticmethod
    def get_missing_ids_or_raise(error):
        """
        The ids of the documents a BulkIndexError of partial updates found missing. Re-raises it with the other
        failures, if there are any.
        """
        failures = [item for item in error.errors if get(item, 'update.status') != 404]
        if failures:
            raise BulkIndexError(f'{len(failures)} document(s) failed to index.', failures) from error
        return {int(get(item, 'update._id')) for item in error.errors}

    @classmethod
    def get_ids_with_unsearchable_replacements(cls, ids):
        """
        Those of these ids that are superseded versions whose concept (or mapping) has a latest version with no document
        flagged latest, as when the import that superseded them hasn't been indexed yet. Writing their documents now
        would leave it out of HEAD search; until then, search finds it by the old version.
        """
        versioned_ids = dict(cls.objects.filter(id__in=ids, is_latest_version=False).exclude(
            id=F('versioned_object_id')).values_list('id', 'versioned_object_id'))
        latest_ids = {}
        for versioned_id, latest_id in cls.objects.filter(
                versioned_object_id__in=set(versioned_ids.values()), is_latest_version=True
        ).values_list('versioned_object_id', 'id'):
            latest_ids.setdefault(versioned_id, set()).add(latest_id)
        searchable = cls.get_ids_flagged_latest_in_search(
            {latest_id for latest in latest_ids.values() for latest_id in latest})
        return {
            _id for _id, versioned_id in versioned_ids.items()
            if latest_ids.get(versioned_id) and not latest_ids[versioned_id] & searchable
        }

    @classmethod
    def get_ids_flagged_latest_in_search(cls, ids):
        """
        Those of these ids that a search finds as the latest version: a document written but not refreshed yet doesn't
        count. All of them in TEST_MODE.
        """
        if get(settings, 'TEST_MODE', False) or not ids:
            return set(ids)
        found = set()
        for batch in chunks(sorted(ids), INDEX_BATCH_SIZE):
            search = cls.get_search_document().search().filter('ids', values=[str(_id) for _id in batch]).filter(
                'term', is_latest_version=True).source(False)
            found.update(int(hit.meta.id) for hit in search[:len(batch)].execute())
        return found

    def belongs_to_non_head_source_version(self):
        versioned_object_id = self.versioned_object_id or self.id
        version_ids = self.__class__.objects.filter(
            parent_id=self.parent_id,
            versioned_object_id=versioned_object_id,
        ).values('id')
        return self.sources.through.objects.filter(
            **{f'{self._meta.model_name}_id__in': version_ids}
        ).exclude(source__version=HEAD).exists()

    def has_pending_source_version_seed(self):
        """Return whether an unfinished source snapshot may include this resource."""
        versioned_object_id = self.versioned_object_id or self.id
        created_at = self.__class__.objects.filter(id=versioned_object_id).values_list(
            'created_at', flat=True
        ).first()
        if not created_at:
            return False

        source_versions = self.parent.versions.exclude(version=HEAD).filter(created_at__gte=created_at)
        for source_version in source_versions:
            seed_task = source_version.get_seed_new_version_task()
            if seed_task and seed_task.state != SUCCESS:
                return True
        return False

    @staticmethod
    def is_strictly_equal(instance1, instance2):
        return instance1.get_checksums() == instance2.get_checksums()

    @staticmethod
    def get_viewable(queryset, user):
        """The concepts or mappings of `queryset` in repos `user` (None or anonymous for the public) can view."""
        if get(user, 'is_staff'):
            return queryset
        if not get(user, 'is_authenticated'):
            return queryset.exclude(public_access=ACCESS_TYPE_NONE)
        return SourceChildMixin.apply_user_criteria(queryset, user)

    @staticmethod
    def apply_user_criteria(queryset, user):
        queryset = queryset.exclude(
            Q(parent__user_id__isnull=False, public_access=ACCESS_TYPE_NONE) & ~Q(parent__user_id=user.id))
        queryset = queryset.exclude(
            Q(parent__organization_id__isnull=False, public_access=ACCESS_TYPE_NONE) &
            ~Q(parent__organization__members__id=user.id)
        )
        return queryset

    @staticmethod
    def apply_attribute_based_filters(queryset, params):
        filters = SourceChildMixin.get_filters_for_criterion(params)
        if filters:
            queryset = queryset.filter(**filters)
        return queryset

    @staticmethod
    def get_filters_for_criterion(params, prefix=None):
        filters = {}
        prefix = (prefix + '__') if prefix and not prefix.startswith('__') else ''
        is_latest = params.get('is_latest', None) in TRUTHY
        include_retired = params.get(INCLUDE_RETIRED_PARAM, None) in TRUTHY
        updated_since = parse_updated_since_param(params)
        updated_by = params.get(UPDATED_BY_USERNAME_PARAM, None)
        if is_latest:
            filters[prefix + 'is_latest_version'] = True
        if not include_retired and not params.get('concept', None) and not params.get('mapping', None):
            filters[prefix + 'retired'] = False
        if updated_since:
            filters[prefix + 'updated_at__gte'] = updated_since
        if updated_by:
            filters[prefix + 'updated_by__username'] = updated_by

        return filters

    def get_source_versions(self, user):
        """URIs of the source versions holding this row that the user can view."""
        if hasattr(self, '_source_versions'):  # loaded for a whole page by load_list_fields
            return self._source_versions
        return list(self.sources.model.get_viewable(self.sources.exclude(version=HEAD), user).order_by(
            'created_at').values_list('uri', flat=True))

    def get_collection_versions(self, user):
        """URIs of the released collection versions holding this resource that the user can view."""
        if hasattr(self, '_collection_versions'):  # loaded for a whole page by load_list_fields
            return self._collection_versions
        expansions = self.filter_by_viewable_collection_version(
            self.expansion_set.exclude(collection_version__version=HEAD), user)
        return sorted(set(expansions.values_list('collection_version__uri', flat=True)))

    @staticmethod
    def filter_by_viewable_collection_version(expansions, user, prefix=''):
        """Expansions of collection versions the user can view, by has_view_access's rule: the version and its HEAD
        both viewable, and the version active (staff: all). One pk lookup per expansion row"""
        from core.collections.models import Collection
        viewable = Collection.get_viewable_versions_criteria(user)
        if viewable is None:
            return expansions
        return expansions.filter(Exists(
            Collection.objects.filter(viewable, id=OuterRef(f'{prefix}collection_version_id'))))

    @property
    def versions(self):
        return self.__class__.objects.filter(
            versioned_object_id=self.versioned_object_id).exclude(id=F('versioned_object_id'))

    @property
    def is_versioned_object(self):
        return self.id == self.versioned_object_id

    @property
    def version_url(self):
        if self.is_versioned_object:
            return getattr(self, '_latest_version_uri', None) or self.get_latest_version().uri
        return self.uri

    @property
    def head(self):
        return self.versioned_object

    @property
    def is_head(self):
        return self.is_versioned_object

    @property
    def owner(self):
        return get(self, 'parent.parent')

    @property
    def owner_name(self):
        return get(self.parent_url_kwargs, 'owner') or ''

    @property
    def owner_type(self):
        return get(self.parent_url_kwargs, 'owner_type')

    @property
    def owner_url(self):
        return to_owner_uri(self.uri)

    @property
    def parent_resource(self):
        return get(self.parent_url_kwargs, 'repo')

    @property
    def parent_url(self):
        return get(self.parent_url_kwargs, 'url')

    @cached_property
    def parent_url_kwargs(self):
        kwargs = to_parent_kwargs_from_uri(self.uri)

        if 'version' in kwargs and kwargs['version'] == HEAD:
            kwargs['version'] = None
        return kwargs

    def retire(self, user, comment=None, reason=None, index=True, counted=True):  # pylint: disable=too-many-arguments
        if self.versioned_object.retired:
            return {'__all__': self.ALREADY_RETIRED}

        return self.__update_retire(True, user, comment or self.WAS_RETIRED, reason, index, counted)

    def unretire(self, user, comment=None):
        if not self.versioned_object.retired:
            return {'__all__': self.ALREADY_NOT_RETIRED}

        return self.__update_retire(False, user, comment or self.WAS_UNRETIRED)

    def __update_retire(  # pylint: disable=too-many-arguments
            self, retired, user, comment, reason=None, index=True, counted=True
    ):
        latest_version = self.get_latest_version() or self.get_last_version()
        new_version = latest_version.clone()
        new_version._index = index  # pylint: disable=protected-access
        new_version._counted = counted  # pylint: disable=protected-access
        new_version.retired = retired
        new_version.comment = comment
        if reason is not None:
            new_version.retire_reason = reason
        errors = new_version.save_as_new_version(user)
        if not errors:
            self.last_retire_version = new_version
        return errors

    @classmethod
    def from_uri_queryset(cls, uri):  # soon to be deleted
        queryset = cls.objects.none()
        from core.collections.utils import is_concept
        is_concept_uri = is_concept(uri)

        try:
            kwargs = get(resolve(uri.split('?')[0]), 'kwargs', {})
            query_params = get_query_params_from_url_string(uri)  # parsing query parameters
            kwargs.update(query_params)
            if 'concept' in kwargs:
                kwargs['concept'] = parse.unquote(kwargs['concept'])
            if 'collection' in kwargs and 'version' in kwargs:
                from core.collections.models import Collection
                collection_version = Collection.get_base_queryset(kwargs).first()
                if collection_version:
                    if 'expansion' in kwargs:
                        expansion = collection_version.expansions.filter(mnemonic=kwargs['expansion']).first()
                    else:
                        expansion = collection_version.expansion
                    if expansion:
                        queryset = expansion.concepts if is_concept_uri else expansion.mappings
            else:
                queryset = cls.get_base_queryset(kwargs)
                if queryset.count() > 1 and \
                        ('concept_version' not in kwargs or 'mapping_version' not in kwargs) and \
                        ('version' not in kwargs):
                    queryset = queryset.filter(is_latest_version=True)
        except:  # pylint: disable=bare-except
            pass

        return queryset

    @classmethod
    def get_parent_and_owner_filters_from_uri(cls, uri):
        filters = {}
        if not uri:
            return filters

        try:
            resolved_uri = resolve(uri)
            kwargs = resolved_uri.kwargs
            filters = cls.get_parent_and_owner_filters_from_kwargs(kwargs)
        except Resolver404:
            pass

        return compact_dict_by_values(filters)

    @staticmethod
    def get_parent_and_owner_filters_from_kwargs(kwargs):
        filters = {}

        if not kwargs:
            return filters

        filters['parent__mnemonic'] = kwargs.get('source')
        if 'org' in kwargs:
            filters['parent__organization__mnemonic'] = kwargs.get('org')
        if 'user' in kwargs:
            filters['parent__user__username'] = kwargs.get('user')

        return filters

    @staticmethod
    def find_container_latest_release(owner_filters, source, collection, requester=None):
        """
        The release `latest` names of this source or collection: the newest `requester` (a request's user) can view, or
        with none given, the newest.
        """
        if source:
            from core.sources.models import Source as Repo
        elif collection:
            from core.collections.models import Collection as Repo
        else:
            return None
        filters = {**owner_filters, 'mnemonic': source or collection}
        return Repo.find_latest_release_for(filters, requester) if requester else (
            Repo.find_latest_released_version_by(filters))

    @classmethod
    def get_filter_by_container_criterion(  # pylint: disable=too-many-arguments
            cls, container_prefix, parent, org, user, container_version, is_latest_released, latest_released_version,
            parent_attr=None
    ):
        parent_attr = parent_attr or container_prefix
        criteria = cls.get_exact_or_criteria(f'{parent_attr}__mnemonic', parent)

        if user:
            criteria &= Q(**{f'{parent_attr}__user__username': user})
        if org:
            criteria &= Q(**{f'{parent_attr}__organization__mnemonic': org})
        if is_latest_released:
            criteria &= Q(**{f'{container_prefix}__version': get(latest_released_version, 'version')})
        if container_version and not is_latest_released:
            criteria &= Q(**{f'{container_prefix}__version': container_version})

        return criteria

    def save(self, *args, force_insert=False, force_update=False, using=None, update_fields=None):
        super().save(*args, force_insert=force_insert, force_update=force_update, using=using,
                     update_fields=update_fields)

        if self.is_latest_version and self._counted is False:
            if self.__class__.__name__ == 'Concept':
                self.parent.update_concepts_count()
            else:
                self.parent.update_mappings_count()

            self._counted = True
            self.save(update_fields=['_counted'])

    def collection_references_uris(self, collection):
        return [f"{collection.uri}references/{_id}/" for _id in self.get_collection_reference_ids(collection)]

    def collection_references(self, collection):
        return self.references.filter(collection=collection)

    def __update_latest_version(self, index, is_latest_version, parent, remove_parent=False, add_parent=False):  # pylint: disable=too-many-arguments
        self._index = index  # pylint: disable=protected-access
        self.is_latest_version = is_latest_version
        self.save(update_fields=['is_latest_version', '_index'])
        if parent:
            if remove_parent:
                self.sources.remove(parent)
            if add_parent:
                self.sources.add(parent)
            if remove_parent or add_parent:
                self.mark_expansion_health_for_head_change()

    def mark_expansion_health_for_head_change(self, *rows):
        """A row leaving or re-entering HEAD changes its class in the expansions that hold it"""
        from core.collections.models import Expansion
        Expansion.mark_health_out_of_date_for_members(
            f'{self.__class__.__name__.lower()}s', [row.id for row in (rows or [self]) if row])

    def set_version_fields(self, data, fields, isolated=False):
        for field in fields:
            if isolated:
                value = data.get(field)
                setattr(self, field, deepcopy(self.ISOLATED_VERSION_DEFAULTS.get(field)) if value is None else value)
            else:
                setattr(self, field, data.get(field, getattr(self, field)))

    def restore_to_head(self):
        versioned_object = self.versioned_object
        parent = versioned_object.parent
        if not versioned_object.is_active:
            versioned_object.is_active = True
            # updated_at moves, so HEAD's cached comparisons and exports see it back
            versioned_object.save(update_fields=['is_active', 'updated_at'])
        versioned_object.sources.add(parent)
        latest_version = versioned_object.get_latest_version()
        if latest_version:
            latest_version.sources.add(parent)
        self.mark_expansion_health_for_head_change(versioned_object, latest_version)
        return latest_version

    def unmark_latest_version(self, index=True, parent=None):
        parent = parent or self.parent
        self.__update_latest_version(index, False, parent, True, False)

    def mark_latest_version(self, index=True, parent=None):
        parent = parent or self.parent
        self.__update_latest_version(index, True, parent, False, True)

    @staticmethod
    def validate_locales_limit(names, descriptions):
        pass

    def _process_prev_latest_version_hierarchy(self, prev_latest, add_prev_version_children):
        pass

    def _process_latest_version_hierarchy(self, prev_latest, parent_concept_uris=None, create_parent_version=True):
        pass

    def _index_on_new_version_creation(self, prev_latest, stale_latest_versions=None):
        if self._index:
            for version in [prev_latest, *(stale_latest_versions or [])]:
                if version:
                    version.index()
            self.index()
            if self.versioned_object_id:  # update_versioned_object saved HEAD's row while indexing was paused
                self.versioned_object.index()

    def lock_versioned_object(self):
        """
        Holds the versioned object's row until the transaction ends, so new versions of it run one at a time. Returns
        the row, with its external ID, if there's one.
        """
        return get(list(self.__class__.objects.select_for_update().filter(
            id=self.versioned_object_id).only('id', 'external_id')), 0)

    def keep_source_access_on_commit(self):
        """Once this row commits, takes any access an open edit of its source sets: that edit's cascade can't reach a
        row inserted after the cascade began. It runs after the commit, so it waits holding no lock of the caller's.
        Call it after the row's last full save, which would write the access it was loaded with."""
        transaction.on_commit(self._take_committed_source_access, robust=True)

    def _take_committed_source_access(self):
        with transaction.atomic():
            # FOR SHARE waits for an access edit still open on the source, and holds off the next until this commits
            with connection.cursor() as cursor:
                cursor.execute('SELECT public_access FROM sources WHERE id = %s FOR SHARE', [self.parent_id])
                row = cursor.fetchone()
            if not row:
                return
            is_updated = self.__class__.objects.filter(id=self.id).exclude(
                public_access=row[0]).update(public_access=row[0])
        self.public_access = row[0]
        if is_updated and self.should_index:
            self.index()

    def _lock_and_get_latest_versions(self):
        """
        Locks the versioned object so concurrent new versions of it run one at a time, then returns its versions flagged
        latest, highest id first (only one unless an earlier race left more), or [None] when there are none. Keeps what
        take_back goes back to.
        """
        versioned_object = self.lock_versioned_object()
        latest_versions = list(
            self.versions.exclude(id=self.id).filter(is_latest_version=True).order_by('-id')
        ) or [None]
        self.replaced = get(latest_versions[0], 'id'), get(versioned_object, 'external_id')
        return latest_versions

    def take_back(self):
        """
        Deletes this version, saved by an update that then failed. The version it replaced is the latest again and HEAD
        is as it was, unless another update has made a newer version since.
        """
        replaced_id, external_id = self.replaced
        with transaction.atomic():
            # the source first, as an edit of its access takes them: the delete updates the source too
            list(self.parent.__class__.objects.select_for_update(no_key=True).filter(id=self.parent_id).only('id'))
            self.lock_versioned_object()
            # it's gone when its own update failed too
            replaced = self.versions.filter(id=replaced_id).first() or self.versions.filter(
                id__lt=self.id).order_by('-id').first()
            if not replaced:
                return
            is_latest = self.versions.filter(id=self.id, is_latest_version=True).exists()
            self.remove_locales()
            self.delete()
            if is_latest:
                # update_versioned_object keeps HEAD's external ID when the version has none
                self.__class__.objects.filter(id=self.versioned_object_id).update(external_id=external_id)
                replaced.mark_latest_version(True, replaced.parent)
                replaced.update_versioned_object()

    def remove_locales(self):
        pass

    @staticmethod
    def get_standard_checksum_error():
        return {'__all__': [SAME_STANDARD_CHECKSUM_ERROR]}

    @classmethod
    def is_standard_checksum_error(cls, errors):
        return errors == cls.get_standard_checksum_error()

    def save_as_new_version(self, user, **kwargs):  # pylint: disable=too-many-branches,too-many-statements,too-many-locals
        cls = self.__class__
        create_parent_version = kwargs.pop('create_parent_version', True)
        parent_concept_uris = kwargs.pop('parent_concept_uris', None)
        add_prev_version_children = kwargs.pop('add_prev_version_children', True)
        _hierarchy_processing = kwargs.pop('_hierarchy_processing', False)
        skip_duplicate_version_check = kwargs.pop('skip_duplicate_version_check', False)
        errors = {}
        self.created_by = self.updated_by = user
        self.version = self.version or generate_temp_version()
        parent = self.parent
        persisted = False
        paused = False  # ends once, on whichever path gets there first
        prev_latest = None
        stale_latest_versions = []
        is_concept = self.__class__.__name__ == 'Concept'
        try:
            with transaction.atomic():
                prev_latest, *stale_latest_versions = self._lock_and_get_latest_versions()
                self.validate_locales_limit(get(self, 'cloned_names'), get(self, 'cloned_descriptions'))
                cls.pause_indexing()
                paused = True
                self.is_latest_version = True
                self.save(**kwargs)

                if self.id:
                    self.keep_source_access_on_commit()
                    self.post_version_create(parent, parent_concept_uris)
                    if not prev_latest or _hierarchy_processing:
                        self.set_checksums()
                    should_process_hierarchy = bool(parent_concept_uris)
                    if prev_latest:
                        if not _hierarchy_processing:
                            if is_concept:
                                self._unsaved_child_concept_uris = prev_latest.child_concept_urls
                            self.set_checksums()
                        if Toggle.get(
                                'PREVENT_DUPLICATE_VERSION_TOGGLE'
                        ) and not _hierarchy_processing and not skip_duplicate_version_check:
                            standard_checksum = prev_latest.checksums.get('standard')
                            if not standard_checksum:
                                standard_checksum = prev_latest.get_checksums(recalculate=True).get('standard')
                            if standard_checksum and self.checksums.get('standard') == standard_checksum:
                                raise ValidationError(self.get_standard_checksum_error())
                        if not self._index:
                            self.prev_latest_version_id = prev_latest.id
                            self.stale_latest_version_ids = [version.id for version in stale_latest_versions]
                        prev_latest.unmark_latest_version(self._index, parent)
                        for stale_version in stale_latest_versions:
                            stale_version.unmark_latest_version(self._index, parent)
                        should_process_hierarchy = should_process_hierarchy or bool(
                            is_concept and prev_latest.parent_concept_urls)
                        if should_process_hierarchy:
                            self._process_prev_latest_version_hierarchy(prev_latest, add_prev_version_children)
                    if should_process_hierarchy:
                        self._process_latest_version_hierarchy(prev_latest, parent_concept_uris, create_parent_version)
                    persisted = True
                    cls.resume_indexing()
                    paused = False

                transaction.on_commit(lambda: self._index_on_new_version_creation(prev_latest, stale_latest_versions))
        except ValidationError as err:
            errors.update(get(err, 'message_dict') or get(err, 'error_dict') or {})
        finally:
            if paused:
                cls.resume_indexing()
            if not persisted:
                # The rollback has already restored prev_latest; re-marking it here could undo a newer writer's demote.
                if self.id:
                    self.remove_locales()
                    self.delete()
                if not errors:
                    errors['non_field_errors'] = [PERSIST_CLONE_ERROR]

        return errors

    @classmethod
    def ids_in(cls, *querysets):
        """The rows whose id one of these querysets gives (each one column of ids): one IN over their UNION ALL,
        which PostgreSQL answers by the primary key. An OR of IN subqueries it can only answer by reading every
        row."""
        first, *rest = [  # an order that decides which rows a queryset gives is kept
            queryset if queryset.query.is_sliced or queryset.query.distinct_fields else queryset.order_by()
            for queryset in querysets]
        return cls.objects.filter(id__in=first.union(*rest, all=True) if rest else first)

    @classmethod
    def ids_of(cls, resources, roots):
        """The ids of the concepts or mappings (a queryset) whose versioned object is one of these. Many are compared
        here: sent with the queries of each reference a build evaluates, they took minutes"""
        if len(roots) <= MAX_ROOTS_IN_QUERY:
            return list(resources.filter(versioned_object_id__in=roots).values_list('id', flat=True))
        return [resource_id for resource_id, root in resources.values_list('id', 'versioned_object_id')
                if root in roots]


class RepoExportVersionMixin:
    """
    The version a URL under its export/ is of: the one it names, else the latest, or for a read by someone who can't
    view that one, the newest they can.
    """
    def get_object(self):
        versions = self.get_queryset()
        if 'version' in self.kwargs:
            instance = versions.first()
        else:
            instance = versions.filter(is_latest_version=True).first()
            if instance and self.request.method in SAFE_METHODS and not instance.has_view_access(self.request.user):
                instance = self.model.get_newest_version(versions, self.request.user) or instance

        if not instance:
            raise Http404()

        self.check_object_permissions(self.request, instance)

        return instance


class ConceptContainerExportMixin(RepoExportVersionMixin):
    permission_classes = (CanViewConceptDictionaryVersion, IsAuthenticated)

    @staticmethod
    def can_manage_export(user, version):
        """Staff and the repo's owners and members may export HEAD, rebuild an export or remove it."""
        return user.is_staff or user.is_superuser or user.is_admin_for(version)

    def get(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        version = self.get_object()
        logger.debug(
            'Export requested for %s version %s', self.entity.lower(), version.version
        )
        if version.is_head and not self.can_manage_export(request.user, version):
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        if version.is_exporting:
            return Response(status=status.HTTP_208_ALREADY_REPORTED)

        if version.has_export():
            export_path = version.get_export_path()
            download_name = version.get_export_download_name(export_path)
            logger.info('Export %s downloads as %s', export_path, download_name)
            export_url = get_export_service().url_for(export_path, filename=download_name)
            if export_url:
                return redirect(export_url)
            logger.error(
                'Export exists for %s version %s but no signed URL was generated.',
                self.entity.lower(),
                version.version,
            )
            return Response(
                {'detail': 'Export exists but could not generate a download URL.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)

    def post(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        version = self.get_object()

        if version.is_head and not self.can_manage_export(request.user, version):
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        logger.debug('%s Export requested for version %s (post)', self.entity, version.version)

        if version.is_exporting:
            return Response(status=status.HTTP_208_ALREADY_REPORTED)

        force_export = request.query_params.get('force', False) in TRUTHY and self.can_manage_export(
            request.user, version)

        if force_export or not version.has_export():
            queued = version.queue_export(request.user)
            return Response(status=status.HTTP_202_ACCEPTED if queued else status.HTTP_409_CONFLICT)

        no_redirect = request.query_params.get('noRedirect', False) in TRUTHY
        if no_redirect:
            return Response(status=status.HTTP_204_NO_CONTENT)

        response = Response(status=status.HTTP_303_SEE_OTHER)
        response['URL'] = version.uri + 'export/'
        return response

    def delete(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        user = request.user
        version = self.get_object()

        if version.is_head and not self.can_manage_export(user, version):
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        if not self.can_manage_export(user, version):
            return HttpResponseForbidden()

        if version.has_export():
            version.delete_export_keys()
            return Response(status=status.HTTP_204_NO_CONTENT)

        return Response(status=status.HTTP_404_NOT_FOUND)


class ConceptContainerProcessingMixin:
    """
    Reading a repo version's processing flag needs view access to it. Clearing the flag needs staff or edit access.

    List this mixin before the base view in the class bases, or APIView.get_permissions takes precedence over this
    one. BaseAPIView.get_object loads the version and checks these permissions.
    """
    writes_content = False  # clearing the flag changes no content, so CanEditConceptDictionary doesn't ask the policy

    def get_permissions(self):
        if self.request.method == 'POST':
            return [CanEditConceptDictionary(), ]

        return [CanViewConceptDictionary(), ]

    def get(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        version = self.get_object()
        is_debug = request.query_params.get('debug', None) in TRUTHY

        if is_debug:
            return Response({'is_processing': version.is_processing, 'process_ids': version._background_process_ids})  # pylint: disable=protected-access

        logger.debug('Processing flag requested for %s version %s', self.resource, version)

        response = Response(status=200)
        response.content = version.is_processing
        return response

    def post(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        version = self.get_object()
        logger.debug('Processing flag clearance requested for %s version %s', self.resource, version)

        version.clear_processing()

        return Response(status=status.HTTP_200_OK)


class RepoLatestVersionMixin:
    """
    `latest` of a source or collection: the newest released version the requester can view. List this mixin before the
    base view.
    """
    def get_object(self, queryset=None):  # pylint: disable=unused-argument
        versions = self.get_queryset()
        release = self.model.get_newest_version(  # a write is to the newest, or refused
            versions, self.request.user, released=True, viewable_only=self.request.method in SAFE_METHODS)
        # with none, a repository the requester can't view is refused, as it is elsewhere
        viewed = release or get(versions.first(), 'head')
        if viewed:
            self.check_object_permissions(self.request, viewed)
        if not release:
            raise Http404()
        return release


class RepoVersionListMixin:
    """
    GET and HEAD on a source's or collection's versions list, which holds the versions the requester can view. List
    this mixin before ListWithHeadersMixin in the class bases, so its HEAD runs first.
    """
    def get_repo_versions(self):
        """Every version of the repositories the URL names."""
        return super().get_queryset()

    def get_queryset(self):
        return self.model.get_viewable(self.get_repo_versions(), self.request.user)

    def get_head(self):
        head = get(self.get_repo_versions().first(), 'head')
        if head:
            self.check_object_permissions(self.request, head)
        return head

    def serialize_list(self, results, paginator=None):
        results = list(results)
        self.model.load_previous_version_uris(results, self.request.user)
        return super().serialize_list(results, paginator)

    def check_repos_permissions(self):
        """
        The list answers only to those who can view every repository among its versions, as the owner and repository
        segments of the URL can each name several, separated by commas. A repository is checked through its HEAD, or
        version by version when it has no HEAD.
        """
        queryset = self.get_repo_versions()
        repo_fields = ('organization_id', 'user_id', 'mnemonic')
        for version in queryset.order_by(*repo_fields).distinct(*repo_fields):
            head = version.head
            repo_versions = queryset.filter(**{field: getattr(version, field) for field in repo_fields})
            for obj in [head] if head else repo_versions:
                self.check_object_permissions(self.request, obj)

    def head(self, request, **kwargs):
        self.check_repos_permissions()
        return super().head(request, **kwargs)
