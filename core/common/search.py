import asyncio
import difflib
import gc
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import urllib
import uuid
from collections import OrderedDict

import aiohttp
import redis
from cid.locals import get_cid
from django.conf import settings
from django.db.models import Case, When, IntegerField
from elasticsearch_dsl import FacetedSearch, Q
from elasticsearch_dsl.query import Query
from pydash import compact, get, has, set_
from sentence_transformers import CrossEncoder
import torch

from core.common.constants import ES_REQUEST_TIMEOUT
from core.common.utils import is_url_encoded_string
from core.side_effects import refuse


logger = logging.getLogger(__name__)

# Exact-case owner field: `owner` is lowercase-normalized, and owner names that differ only in case belong to
# different users or orgs.
EXACT_OWNER_FIELD = 'owner_text.keyword'


def get_visible_repo_criteria(user):
    """ES filter for concepts in repos the user can view: public ones, their own and their orgs'.
    None for staff, who can view everything."""
    if get(user, 'is_staff'):
        return None
    should = [Q('term', public_can_view=True)]
    if get(user, 'is_authenticated'):
        should.append(Q('bool', must=[Q('term', owner_type='User'), Q('term', **{EXACT_OWNER_FIELD: user.username})]))
        org_mnemonics = list(user.organizations.values_list('mnemonic', flat=True))
        if org_mnemonics:
            should.append(Q('bool', must=[
                Q('term', owner_type='Organization'), Q('terms', **{EXACT_OWNER_FIELD: org_mnemonics})]))
    return Q('bool', should=should, minimum_should_match=1)


class CustomESFacetedSearch(FacetedSearch):
    def __init__(  # pylint: disable=dangerous-default-value,too-many-arguments
            self, query=None, filters=None, sort=(), _search=None, extra_facets=None, only=None):
        """
        extra_facets: facets to compute alongside the class's, by name.
        only: the names of the facets to compute, with no hits. The filters narrow the search itself, so none of these
        facets can be filtered on.
        """
        self._search = _search
        self.only = only
        if extra_facets:
            self.facets = {**self.facets, **extra_facets}
        if only and set(only) & set(filters or {}):
            raise ValueError('A facet in only can not be filtered on.')
        super().__init__(query=query, filters=filters or {}, sort=sort)
        if only:  # after the filters, which can be of any facet
            self.facets = {name: self.facets[name] for name in only}

    def filter(self, search):
        if not self.only:
            return super().filter(search)
        search = search.extra(size=0, track_total_hits=False)
        for criterion in self._filters.values():
            search = search.filter(criterion)
        return search

    def aggregate(self, search):
        if not self.only:
            super().aggregate(search)
            return
        for name in self.only:  # named as the response reads them
            search.aggs.bucket(f'_filter_{name}', 'filter', filter=Q('match_all')).bucket(
                name, self.facets[name].get_aggregation())

    def highlight(self, search):
        return search if self.only else super().highlight(search)

    def add_filter(self, name, filter_values):
        """
        A filter can also be an ES criterion: every facet but `name` counts within it, while the `name` facet
        counts all its values (none of them shown as selected).
        """
        if isinstance(filter_values, Query):
            self._filters[name] = filter_values
            return
        super().add_filter(name, filter_values)

    @staticmethod
    def format_search_str(search_str):
        return f"{search_str}*".replace('**', '*')

    def query(self, search, query):
        if self._search:
            from_search = self._search.to_dict()
            return search.update_from_dict(from_search)
        if query:
            search_str = self.format_search_str(query)
            if self.fields:
                return search.filter('query_string', fields=self.fields, query=search_str)

            return search.query('multi_match', query=search_str)
        return search

    def params(self, **kwargs):
        self._s = self._s.params(**kwargs)


class CustomESSearch:
    MUST_HAVE_PREFIX = '+'
    MUST_NOT_HAVE_PREFIX = ' -'
    MUST_HAVE_REGEX = fr'\{MUST_HAVE_PREFIX}(\w+)'
    MUST_NOT_HAVE_REGEX = fr'\{MUST_NOT_HAVE_PREFIX}(\w+)'

    def __init__(self, dsl_search, document=None):
        self._dsl_search = dsl_search
        self.document = document
        self.queryset = None
        self.max_score = None
        self.scores = {}
        self.highlights = {}
        self.score_stats = None
        self.score_distribution = None
        self.total = 0
        # False when reranking was asked for and the rerank endpoint couldn't score
        self.reranked = True

    @classmethod
    def get_must_haves(cls, search_str):
        return set(re.findall(cls.MUST_HAVE_REGEX, search_str))

    @classmethod
    def get_must_not_haves(cls, search_str):
        return set(re.findall(cls.MUST_NOT_HAVE_REGEX, search_str))

    @staticmethod
    def get_wildcard_search_string(_str):
        return f"{_str}*".replace(' ', '*').replace('**', '*')

    @staticmethod
    def get_search_string(search_str, lower=True, decode=True):
        if lower:
            search_str = str(search_str).lower()
        if decode:
            search_str = str(search_str).replace('**', '*')
            starts_with_asterisk = search_str.startswith('*')
            ends_with_asterisk = search_str.endswith('*')
            if starts_with_asterisk:
                search_str = search_str[1:]
            if ends_with_asterisk:
                search_str = search_str[:-1]
            search_str = search_str if is_url_encoded_string(search_str) else urllib.parse.quote_plus(search_str)
            if starts_with_asterisk:
                search_str = f'*{search_str}'
            if ends_with_asterisk:
                search_str = f'{search_str}*'

        return search_str

    @staticmethod
    def get_fuzzy_match_criterion(search_str, fields, boost_divide_by=10, expansions=5):
        criterion = None
        for attr, meta in fields.items():
            criteria = CustomESSearch.fuzzy_criteria(search_str, attr, meta['boost'] / boost_divide_by, expansions)
            criterion = criteria if criterion is None else criterion | criteria
        return criterion

    @staticmethod
    def get_wildcard_match_criterion(search_str, fields):
        cls = CustomESSearch
        criterion = None
        code_fields = ['id', 'same_as_map_codes', 'other_map_codes', 'mnemonic']
        _fields = {k: v for k, v in fields.items() if k not in code_fields} if ' ' in search_str else fields
        _code_fields = {k: v for k, v in fields.items() if k in code_fields}
        for attr, meta in _fields.items():
            lower = meta['lower'] if 'lower' in meta else True
            decode = meta['decode'] if 'decode' in meta else True
            _search_str = cls.get_wildcard_search_string(
                cls.get_search_string(search_str, decode=decode, lower=lower)
            )
            criteria = cls.get_wildcard_criteria(attr, _search_str, meta['boost'])
            criterion = criteria if criterion is None else criterion | criteria
        for attr, meta in _code_fields.items():
            lower = meta['lower'] if 'lower' in meta else True
            decode = meta['decode'] if 'decode' in meta else True
            _search_str = cls.get_wildcard_search_string(
                cls.get_search_string(f"*{search_str}", decode=decode, lower=lower)
            )
            criteria = cls.get_wildcard_criteria(attr, _search_str, meta['boost'])
            criterion = criteria if criterion is None else criterion | criteria
        return criterion

    @staticmethod
    def get_exact_match_criterion(
            search_str, match_phrase_fields_list, match_word_fields_map):
        criterion = None
        if match_phrase_fields_list:
            criterion = CustomESSearch.get_match_phrase_criteria(match_phrase_fields_list[0], search_str, 5)
            for attr in match_phrase_fields_list[1:]:
                criterion |= CustomESSearch.get_match_phrase_criteria(attr, search_str, 5)

        for field, meta in match_word_fields_map.items():
            if ' or ' in search_str.lower():
                criteria = CustomESSearch.get_or_match_criteria(field, search_str, meta['boost'])
            else:
                criteria = CustomESSearch.get_match_criteria(field, search_str, meta['boost'])
            criterion = criteria if criterion is None else criterion | criteria
        return criterion

    @staticmethod
    def get_match_phrase_criteria(field, search_str, boost):
        if field in ['external_id', '_name', '_synonyms', 'repo_owner'] or field.startswith('_'):
            return CustomESSearch.get_term_match_criteria(field, search_str, boost)

        return Q(
            'match_phrase', **{field: {'query': search_str.lower(), 'boost': boost + 75}}
        ) | CustomESSearch.get_prefix_criteria(field, search_str.lower(), boost + 50)

    @staticmethod
    def get_term_match_criteria(field, search_str, boost):
        return Q('term', **{field: {'value': search_str, 'boost': boost + 100, 'case_insensitive': True}})

    @staticmethod
    def get_prefix_criteria(field, search_str, boost):
        return Q('match_phrase_prefix', **{field: {'query': search_str.lower(), 'boost': boost, "max_expansions": 20}})

    @staticmethod
    def get_match_criteria(field, search_str, boost):
        return Q(
            'match',
            **{
                field: {
                    'query': search_str,
                    'boost': boost,
                    'auto_generate_synonyms_phrase_query': False,
                    'operator': 'AND'
                }
            }
        )

    @staticmethod
    def get_or_match_criteria(field, search_str, boost):
        return Q(
            'match',
            **{
                field: {
                    'query': search_str,
                    'boost': boost,
                    'auto_generate_synonyms_phrase_query': False,
                    'operator': 'OR'
                }
            }
        )

    @staticmethod
    def get_wildcard_criteria(field, search_str, boost):
        return Q("wildcard", **{field: {'value': search_str, 'boost': boost, 'case_insensitive': True}})

    @staticmethod
    def fuzzy_criteria(search_str, field, boost=0, max_expansions=10):
        criterion = CustomESSearch.__fuzzy_criteria(boost, field, max_expansions, search_str)
        words = compact(search_str.split())
        if len(words) > 1:
            for word in words:
                criterion |= CustomESSearch.__fuzzy_criteria(boost, field, max_expansions, word)
        return criterion

    @staticmethod
    def __fuzzy_criteria(boost, field, max_expansions, word):
        return Q(
            {'fuzzy': {field: {'value': word, 'boost': boost, 'fuzziness': 'AUTO', 'max_expansions': max_expansions}}})

    def apply_aggregation_score_histogram(self):
        self._dsl_search.aggs.bucket(
            "distribution", "histogram", script="_score", interval=1, min_doc_count=1)

    def apply_aggregation_score_stats(self):
        self._dsl_search.aggs.bucket("score", "stats", script="_score")

    def __address_duplicates(self, hits):
        duplicate_docs = []
        traversed = {}
        try:
            for hit in hits:
                data = hit.to_dict()
                _id = get(hit, 'meta.id')
                mnemonic = get(data, 'id')
                if not mnemonic or not _id:
                    continue
                if mnemonic in traversed:
                    duplicate_docs.append(hit)
                    duplicate_docs.append(traversed[mnemonic])
                else:
                    traversed[mnemonic] = hit
            if duplicate_docs:
                ids = [get(d, 'meta.id') for d in duplicate_docs]
                doc = duplicate_docs[0].__class__()
                doc.update(doc.django.model.objects.filter(id__in=ids))
                return True
        except:  # pylint: disable=bare-except
            return False
        return False

    @staticmethod
    def get_highlight(hit):
        """
        The hit's highlight, with what its inner hits highlighted under their own field names: a concept matched by a
        release's own mapped codes (OpenConceptLab/ocl_online#703) is highlighted in its release_map_codes entry.
        """
        highlight = get(hit, 'highlight')
        highlight = highlight.to_dict() if highlight else {}
        inner_hits = get(hit, 'inner_hits')
        for inner in (inner_hits.to_dict() if inner_hits else {}).values():
            for inner_hit in get(inner, 'hits.hits') or []:
                for field, fragments in (get(inner_hit, 'highlight') or {}).items():
                    highlight.setdefault(field.split('.')[-1], fragments)
        return highlight

    def _rerank_hits(self, hits, txt, encoder_model, budget=None):
        """The hits with rerank scores, and whether they have them: not when the rerank endpoint is unavailable."""
        try:
            return Reranker(encoder_model, budget=budget).rerank(
                txt=txt, hits=hits, name_key='name', source_attr='_source', should_convert_source_to_dict=True,
                order_results=False, synonyms_key='synonyms'
            ), True
        except RerankerUnavailable as ex:
            logger.warning('Reranking skipped: %s', ex)
            self.reranked = False
            return hits, False

    def to_queryset(  # pylint:disable=too-many-locals,too-many-arguments
            self, keep_order=True, normalized_score=False, exact_count=True, txt=None,
            encoder_model=None, address_duplicates=False, brief=False, rerank_budget=None
    ):
        """
        This method return a django queryset from the an elasticsearch result.
        It cost a query to the sql db.
        """
        encoder = bool(txt)
        s, hits, total = self.__get_response(exact_count, encoder)
        if address_duplicates and self.__address_duplicates(hits):
            s, hits, total = self.__get_response(exact_count, encoder)

        max_score = hits.max_score or 1
        cid = get_cid()
        start_time = time.time()
        hits = hits.hits
        if encoder:
            hits, encoder = self._rerank_hits(hits, txt, encoder_model, rerank_budget)
        print(f"[{cid}] Cross encoder time: {time.time() - start_time} seconds")
        for result in hits:
            _id = get(result, '_id')
            rerank_score = get(result, 'search_rerank_score')
            raw_score = get(result, '_score') or 0
            self.scores[int(_id)] = {
                'raw': raw_score,
                'rerank': rerank_score,
                'normalized': rerank_score if encoder else (raw_score / max_score)
            } if normalized_score else raw_score
            highlight = self.get_highlight(result)
            if highlight:
                self.highlights[int(_id)] = highlight
        if self.document and self.document.__name__ == 'RepoDocument':
            from core.sources.models import Source
            from core.collections.models import Collection
            qs = compact([
                (Source if result.meta.index == 'sources' else Collection).objects.filter(
                    id=result.meta.id
                ).first() for result in s
            ])
        else:
            pks = [result.meta.id for result in s]
            if len(pks) == 1:
                qs = self._dsl_search._model.objects.filter(pk=pks[0])  # pylint: disable=protected-access
            else:
                qs = self._dsl_search._model.objects.filter(pk__in=pks)  # pylint: disable=protected-access
            if self.document and self.document.__name__ == 'ConceptDocument':
                qs = qs.prefetch_related('names')
                if not brief:
                    qs = qs.prefetch_related('descriptions').select_related('created_by', 'updated_by')
            elif self.document and self.document.__name__ == 'MappingDocument' and not brief:
                qs = qs.select_related('from_concept', 'to_concept').prefetch_related(
                    'from_concept__names', 'to_concept__names')
            if keep_order:
                preserved_order = Case(
                    *[When(pk=pk, then=pos) for pos, pk in enumerate(pks)],
                    output_field=IntegerField()
                )
                qs = qs.order_by(preserved_order)
        self.queryset = qs
        self.total = total or 0

    def get_aggregations(self, verbose=False, raw=False):
        s, _, total = self.__get_response()

        result = s.aggs.to_dict()
        if raw:
            return result
        self.max_score = result['score']['max']
        self.total = total or 0
        if not self.max_score:  # no hits: no scores to bucket
            return []
        return self._get_score_buckets(
            self.max_score, result['distribution']['buckets'], verbose)

    @staticmethod
    def _get_score_buckets(max_score, buckets, verbose=False):
        high_threshold = max_score * 0.8
        low_threshold = max_score * 0.5

        def get_confidence(threshold):
            return round((threshold/max_score) * 100, 2)

        def build_confidence(_bucket):
            scores = _bucket['scores']
            if scores:
                _bucket['confidence'] = f"~{get_confidence(sum(scores) / len(scores))}%"
            if not verbose:
                _bucket = {k: v for k, v in _bucket.items() if k in ['name', 'threshold', 'total', 'confidence']}
            return _bucket

        def build_bucket(name, confidence_threshold, threshold=None, confidence_prefix='>='):
            threshold = threshold or confidence_threshold
            return {
                'name': name,
                'threshold': round(threshold, 2),
                'scores': [],
                'doc_counts': [],
                'confidence': f"{confidence_prefix}{get_confidence(confidence_threshold)}%",
                'total': 0
            }

        def append_to_bucket(_bucket, _score, count):
            _bucket['scores'].append(_score)
            _bucket['doc_counts'].append(count)
            _bucket['total'] += count

        high = build_bucket('high', high_threshold)
        medium = build_bucket('medium', low_threshold)
        low = build_bucket('low', low_threshold, 0.01, '<')

        for bucket in buckets:
            score = bucket['key']
            doc_count = bucket['doc_count']

            if score >= high_threshold:
                append_to_bucket(high, score, doc_count)
            elif score < low_threshold:
                append_to_bucket(low, score, doc_count)
            else:
                append_to_bucket(medium, score, doc_count)

        return [build_confidence(high), build_confidence(medium), build_confidence(low)]

    def __get_response(self, exact_count=True, load_fields=False):
        # Do not query again if the es result is already cached
        total = None
        if not hasattr(self._dsl_search, '_response'):
            # We only need the meta fields with the models ids
            s = self._dsl_search.source(
                excludes=['_embeddings', '_synonyms_embeddings']
            ) if load_fields else self._dsl_search.source(fields=['id'])
            s = s.params(request_timeout=ES_REQUEST_TIMEOUT)
            s = s.params(track_total_hits=exact_count, request_cache=True)
            s = s.execute()
            hits = s.hits
            self.max_score = hits.max_score
            if exact_count:
                total = hits.total.value
            return s, hits, total
        return self._dsl_search, None, total


class RerankScoreCache:
    """
    Rerank scores in Redis. It must never slow reranking down: its own client fails fast (short timeouts, no retries),
    and after an error this process skips Redis for RERANKER_SCORE_CACHE_RETRY_SECONDS.
    """
    client = None
    client_pid = None
    unavailable_until = 0.0
    lock = threading.Lock()

    @classmethod
    def is_enabled(cls):
        return settings.RERANKER_SCORE_CACHE_SECONDS > 0 and time.monotonic() >= cls.unavailable_until

    @classmethod
    def get_client(cls):
        if cls.client is None or cls.client_pid != os.getpid():
            with cls.lock:
                if cls.client is None or cls.client_pid != os.getpid():  # gunicorn forks workers
                    from core.capacity.limiter import build_redis_client  # pylint: disable=import-outside-toplevel
                    cls.client = build_redis_client(timeout=settings.RERANKER_SCORE_CACHE_TIMEOUT_SECONDS)
                    cls.client_pid = os.getpid()
        return cls.client

    @classmethod
    def get_many(cls, keys):
        if not keys or not cls.is_enabled():
            return {}
        try:
            values = cls.get_client().mget(keys)
        except Exception as ex:  # pylint: disable=broad-except
            cls.mark_unavailable(ex)
            return {}
        return {key: float(value) for key, value in zip(keys, values) if value is not None}

    @classmethod
    def set_many(cls, scores):
        if not scores or not cls.is_enabled() or refuse('cache write', 'rerank scores'):
            return
        try:
            pipeline = cls.get_client().pipeline(transaction=False)
            for key, score in scores.items():
                pipeline.set(key, repr(score), ex=settings.RERANKER_SCORE_CACHE_SECONDS)
            pipeline.execute()
        except Exception as ex:  # pylint: disable=broad-except
            cls.mark_unavailable(ex)

    @classmethod
    def mark_unavailable(cls, error):
        cls.unavailable_until = time.monotonic() + settings.RERANKER_SCORE_CACHE_RETRY_SECONDS
        logger.warning('Rerank score cache skipped for %s s: %s', settings.RERANKER_SCORE_CACHE_RETRY_SECONDS, error)


class RerankEndpointStatus:
    """
    Whether the rerank endpoint is down. After it hangs or can't be reached, requests skip it for
    RERANKER_SERVICE_RETRY_SECONDS, then one request, the probe, tries it again. Shared through Redis; a cooldown
    Redis couldn't record is kept in this process until it ends. A probe's outcome applies only to the cooldown it
    claimed, so a stale probe never clears a newer one.
    """
    UP, DOWN, PROBE = 'up', 'down', 'probe'
    DOWN_KEY = 'rerank_endpoint:down_until'
    PROBE_KEY = 'rerank_endpoint:probe'
    # a probe's claim outlives the probe's own timeout by this much, so its outcome still counts
    CLAIM_MARGIN_SECONDS = 10
    local_down_until = None
    local_probe_token = None
    local_probe_until = 0.0
    lock = threading.Lock()

    @classmethod
    def check(cls, probe_seconds):
        """
        (status, probe): DOWN while it's skipped; PROBE, with the claim to hand back with its outcome, for the one
        request that tries it again once its retry time comes; else UP.
        """
        now = time.time()
        client = cls._get_shared_client()
        if client is not None:
            with cls.lock:
                local_down_until = cls.local_down_until
            if local_down_until is not None and now < local_down_until:
                return cls.DOWN, None
            try:
                return cls._check_shared(client, now, probe_seconds)
            except Exception as ex:  # pylint: disable=broad-except
                RerankScoreCache.mark_unavailable(ex)
        return cls._check_local(now, probe_seconds)

    @classmethod
    def mark_down(cls, probe=None):
        """Skip it from now. A probe's failure only counts while the cooldown it claimed is still the current one."""
        until = time.time() + settings.RERANKER_SERVICE_RETRY_SECONDS
        if probe is None or probe[0] == 'shared':
            client = cls._get_shared_client()
            if client is not None and not refuse('cache write', 'rerank endpoint status'):
                try:
                    if cls._apply_shared(client, probe, lambda pipeline: pipeline.set(
                            cls.DOWN_KEY, repr(until),
                            ex=math.ceil(settings.RERANKER_SERVICE_RETRY_SECONDS) + 300).delete(cls.PROBE_KEY)):
                        logger.warning('Rerank endpoint skipped for %s s', settings.RERANKER_SERVICE_RETRY_SECONDS)
                    return
                except Exception as ex:  # pylint: disable=broad-except
                    RerankScoreCache.mark_unavailable(ex)
        with cls.lock:
            if probe is not None and probe[0] == 'local' and not cls._owns_local_probe(probe):
                return
            cls.local_down_until = until
            cls.local_probe_token = None
        logger.warning('Rerank endpoint skipped for %s s', settings.RERANKER_SERVICE_RETRY_SECONDS)

    @classmethod
    def mark_up(cls, probe):
        """The endpoint isn't hung after all: use it again, unless the cooldown it claimed has since been replaced."""
        if probe[0] == 'shared':
            client = cls._get_shared_client()
            if client is not None and not refuse('cache write', 'rerank endpoint status'):
                try:
                    cls._apply_shared(client, probe, lambda pipeline: pipeline.delete(cls.DOWN_KEY, cls.PROBE_KEY))
                except Exception as ex:  # pylint: disable=broad-except
                    RerankScoreCache.mark_unavailable(ex)
            return
        with cls.lock:
            if cls._owns_local_probe(probe):
                cls.local_down_until = None
                cls.local_probe_token = None

    @classmethod
    def reset(cls):
        with cls.lock:
            cls.local_down_until = None
            cls.local_probe_token = None
            cls.local_probe_until = 0.0

    @classmethod
    def _get_shared_client(cls):
        return RerankScoreCache.get_client() if time.monotonic() >= RerankScoreCache.unavailable_until else None

    @classmethod
    def _check_shared(cls, client, now, probe_seconds):
        observed = client.get(cls.DOWN_KEY)
        if observed is None:
            return cls.UP, None
        if now < float(observed):
            return cls.DOWN, None
        token = uuid.uuid4().hex
        claimed = cls._apply_shared(
            client, ('shared', observed, None),
            lambda pipeline: pipeline.set(
                cls.PROBE_KEY, token, ex=math.ceil(probe_seconds) + cls.CLAIM_MARGIN_SECONDS))
        return (cls.PROBE, ('shared', observed, token)) if claimed else (cls.DOWN, None)

    @classmethod
    def _apply_shared(cls, client, probe, write):
        """
        Write atomically, and, for a probe, only while the cooldown it observed is still current and the probe still
        holds it (or, to claim it, nobody does). False when the state has moved on.
        """
        with client.pipeline() as pipeline:
            try:
                if probe is not None:
                    _, observed, token = probe
                    pipeline.watch(cls.DOWN_KEY, cls.PROBE_KEY)
                    current_probe = pipeline.get(cls.PROBE_KEY)
                    if pipeline.get(cls.DOWN_KEY) != observed or current_probe != (
                            None if token is None else token.encode()):
                        return False
                    pipeline.multi()
                write(pipeline)
                pipeline.execute()
                return True
            except redis.WatchError:
                return False

    @classmethod
    def _check_local(cls, now, probe_seconds):
        with cls.lock:
            if cls.local_down_until is None:
                return cls.UP, None
            if now < cls.local_down_until or (cls.local_probe_token is not None and now < cls.local_probe_until):
                return cls.DOWN, None
            token = uuid.uuid4().hex
            cls.local_probe_token = token
            cls.local_probe_until = now + probe_seconds + cls.CLAIM_MARGIN_SECONDS
            return cls.PROBE, ('local', cls.local_down_until, token)

    @classmethod
    def _owns_local_probe(cls, probe):
        _, down_until, token = probe
        return cls.local_probe_token == token and cls.local_down_until == down_until


class RerankEndpointDown(Exception):
    """The rerank endpoint is being skipped after it timed out or couldn't be reached."""


class RerankerUnavailable(Exception):
    """The rerank endpoint can't score now, and no model is loaded in-process to score instead."""


class RerankBudgetSpent(Exception):
    """The request has no time left for the rerank endpoint, or the endpoint already failed in it."""


class RerankBudget:
    """
    An API request's time for the rerank endpoint (RERANKER_SERVICE_BUDGET_SECONDS), shared by all its batches and rows.
    A ranking's calls wait at most what's left, and once it's spent or the endpoint fails, the request stops calling it.
    """
    def __init__(self, seconds=None):
        self.remaining = settings.RERANKER_SERVICE_BUDGET_SECONDS if seconds is None else seconds
        self.failed = False

    def get_remaining(self):
        if self.failed:
            raise RerankBudgetSpent('The rerank endpoint already failed in this request.')
        if self.remaining <= 0:
            self.failed = True
            raise RerankBudgetSpent('This request has no time left for the rerank endpoint.')
        return self.remaining

    def spend(self, seconds):
        self.remaining -= seconds

    def mark_failed(self):
        self.failed = True


class Reranker:
    """Rerank semantic search hits with model-specific score normalization."""

    ENCODERS = [
        # Best and Fastest overall lightweight medical reranker
        # Size: ~110M
        # Speed: similar to MiniLM CrossEncoder
        # Training: includes clinical, medical, question-answering datasets
        # Output: positive similarity scores (not raw logits!)
        # 0.6B params
        # https://huggingface.co/BAAI/bge-reranker-v2-m3
        "BAAI/bge-reranker-v2-m3",

        # Model: jinhybr/OA-MedBERT-cross-encoder or similar
        # Size: ~110M
        # Domain: PubMed abstracts, biomedical QA
        # Type: binary classifier (logits)
        # Not huggin face model -- ???
        # "jinhybr/OA-MedBERT-cross-encoder",

        # Model: microsoft/BioLinkBERT-base
        # Type: CrossEncoder
        # Size: ~120M
        # Domain: UMLS, PubMed, MeSH, SNOMED (closest to OCL)
        # Not huggin face model -- doesn't work with sentence_transformers
        # "microsoft/BioLinkBERT-base",

        # 22.7M params
        # https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2
        # doesn't work with logits, so not between 0-1
        "cross-encoder/ms-marco-MiniLM-L-6-v2",
    ]
    SCORE_KEY = 'search_rerank_score'
    MISSING_SCORE = -1000000.0
    SCORE_CACHE_KEY_PREFIX = 'rerank_score:v2:'
    CUSTOM_ENCODER_CACHE = OrderedDict()
    CUSTOM_ENCODER_CACHE_LOCK = threading.Lock()
    CUSTOM_ENCODER_LOAD_LOCKS = {}
    DEFAULT_ENCODER_PREDICT_LOCK = threading.Lock()

    LOCAL_MAX_LENGTH = 128
    # scores are cached per backend, as the endpoint's and in-process ones may differ (e.g. by truncation)
    LOCAL_BACKEND = f'local max_length={LOCAL_MAX_LENGTH}'
    SERVICE_ERRORS = (
        aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, IndexError, RerankBudgetSpent,
        RerankEndpointDown)
    # a call that waited this long and timed out means the endpoint is down, not that the request's budget ran low
    DOWN_AFTER_TIMEOUT_SECONDS = 5

    def __init__(self, model_name=None, budget=None):
        self.model_name = model_name or None
        self.budget = budget or RerankBudget()
        self.call_started_at = None
        self.encoder_state = self._get_encoder_state(self.model_name)
        self.encoder = self.encoder_state['encoder']
        self.encoder_predict_lock = self.encoder_state['predict_lock']

    def rerank(  # pylint: disable=too-many-arguments
            self, hits, txt, name_key='name', source_attr=None, should_convert_source_to_dict=True,
            score_key=None, order_results=True, synonyms_key=None):
        scores = self._predict_scores(
            hits, txt, name_key, source_attr, should_convert_source_to_dict, synonyms_key)
        return self._assign_score(hits, scores, score_key, order_results)

    @property
    def default_model(self):
        return self._get_default_model_name()

    @classmethod
    def _get_default_model_name(cls):
        """Return the default boot-time reranker model name."""
        return settings.ENCODER_MODEL_NAME

    # private
    def _predict_scores(  # pylint: disable=too-many-arguments
            self, hits, txt, name_key, source_attr, should_convert_source_to_dict, synonyms_key=None):
        if not hits or not txt:
            return []
        # Keep unscorable candidates sortable while remaining JSON-safe.
        scores_full = [self.MISSING_SCORE] * len(hits)
        if not isinstance(txt, str) or not txt.strip():
            return scores_full

        valid = []
        for i, hit in enumerate(hits):
            source = self._get_source(hit, source_attr, should_convert_source_to_dict)
            for doc in self._get_candidate_texts(txt, source, name_key, synonyms_key):
                valid.append((i, doc))
        if not valid:
            return scores_full
        doc_scores = self._score_texts(txt, list(dict.fromkeys(doc for _, doc in valid)))
        # A hit scores as its best-matching text, so an exact synonym match is not lost to a dissimilar name.
        for i, doc in valid:
            scores_full[i] = max(scores_full[i], doc_scores[doc])

        return scores_full

    def _score_texts(self, txt, docs):
        """
        Each distinct text's score against txt. All come from one backend, so a ranking never mixes the endpoint's
        scores with in-process ones: when the endpoint fails, every text is scored in-process.
        """
        if self.uses_service:
            try:
                return self._score_texts_with(txt, docs, self._predict_with_service, self.service_backend)
            except self.SERVICE_ERRORS as ex:
                self.budget.mark_failed()
                if not self.encoder:
                    raise RerankerUnavailable(self._describe_error(ex)) from ex
                logger.warning('Rerank endpoint failed, scoring in-process: %s', self._describe_error(ex))
        return self._score_texts_with(txt, docs, self._predict_locally, self.LOCAL_BACKEND)

    def _score_texts_with(self, txt, docs, predict, backend):
        """Scores cached for this backend from Redis, the rest from predict."""
        keys = {doc: self._get_score_cache_key(txt, doc, backend) for doc in docs}
        cached = RerankScoreCache.get_many(list(keys.values()))
        doc_scores = {doc: float(cached[key]) for doc, key in keys.items() if key in cached}
        missing = [doc for doc in docs if doc not in doc_scores]
        if missing:
            new_scores = {doc: float(score) for doc, score in zip(missing, predict(txt, missing))}
            doc_scores.update(new_scores)
            RerankScoreCache.set_many({keys[doc]: score for doc, score in new_scores.items()})
        return doc_scores

    @property
    def service_backend(self):
        return f'tei {settings.RERANKER_SERVICE_URL}'

    @property
    def uses_service(self):
        """The default model is scored by the rerank endpoint when there is one; other models load in-process."""
        return bool(settings.RERANKER_SERVICE_URL) and self.model_name in (None, self.default_model)

    def _predict_locally(self, txt, docs):
        with self.encoder_predict_lock:
            return self.encoder.predict([(txt, doc) for doc in docs], **self._get_predict_kwargs())

    def _predict_with_service(self, txt, docs):
        """Scores from the TEI /rerank endpoint, in batches it accepts, in the order of docs."""
        batch_size = max(1, settings.RERANKER_SERVICE_BATCH_SIZE)
        batches = [docs[start:start + batch_size] for start in range(0, len(docs), batch_size)]
        remaining = self.budget.get_remaining()
        status, probe = RerankEndpointStatus.check(probe_seconds=remaining)
        if status == RerankEndpointStatus.DOWN:
            raise RerankEndpointDown('The rerank endpoint is skipped for now.')
        started_at = time.monotonic()
        self.call_started_at = started_at
        try:
            answers = asyncio.run(self._fetch_from_service(txt, batches, remaining))
        except Exception as ex:
            # a timeout counts only if the unanswered call itself had long enough, not just the request
            hung = isinstance(ex, TimeoutError) and \
                time.monotonic() - self.call_started_at >= self.DOWN_AFTER_TIMEOUT_SECONDS
            if hung or isinstance(ex, aiohttp.ClientConnectorError):
                RerankEndpointStatus.mark_down(probe)
            elif probe:  # an error answer, a dropped connection or a short last batch: it isn't hung
                RerankEndpointStatus.mark_up(probe)
            raise
        finally:
            self.budget.spend(time.monotonic() - started_at)
        if probe:
            RerankEndpointStatus.mark_up(probe)
        return [score for answer in answers for score in answer]

    @staticmethod
    def _describe_error(error):
        """The error's type and HTTP status, never its text, which a gateway could fill with a request header."""
        status = getattr(error, 'status', None)
        return f'{type(error).__name__} {status}' if status else type(error).__name__

    @staticmethod
    def _read_batch_scores(answer, size):
        """A batch's scores in the order of its texts, or ValueError unless each text has one score from 0 to 1."""
        if not isinstance(answer, list) or len(answer) != size:
            raise ValueError('The rerank endpoint did not score every text.')
        scores = [None] * size
        for item in answer:
            index, score = get(item, 'index'), get(item, 'score')
            if type(index) is not int or not 0 <= index < size or scores[index] is not None:  # pylint: disable=unidiomatic-typecheck
                raise ValueError('The rerank endpoint answered with an invalid index.')
            if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
                raise ValueError('The rerank endpoint answered with an invalid score.')
            scores[index] = float(score)
        return scores

    async def _fetch_from_service(self, txt, batches, timeout):
        """Every batch's answer, all within timeout, which cancels the call wherever it is: headers or body."""
        async with asyncio.timeout(timeout):
            async with aiohttp.ClientSession(headers=self._get_service_headers()) as session:
                answers = []
                for batch in batches:
                    self.call_started_at = time.monotonic()
                    async with session.post(
                            f'{settings.RERANKER_SERVICE_URL}/rerank',
                            json={'query': txt, 'texts': batch, 'truncate': True, 'raw_scores': False}
                    ) as response:
                        response.raise_for_status()
                        answers.append(self._read_batch_scores(await response.json(content_type=None), len(batch)))
                return answers

    @staticmethod
    def _get_service_headers():
        headers = {'Content-Type': 'application/json'}
        if settings.RERANKER_SERVICE_TOKEN:
            headers['Authorization'] = f'Bearer {settings.RERANKER_SERVICE_TOKEN}'
        return headers

    def _get_score_cache_key(self, txt, doc, backend=None):
        model_name = self.model_name or self.default_model or ''
        # JSON keeps the parts apart whatever characters they hold
        digest = hashlib.sha256(
            json.dumps([backend or self.LOCAL_BACKEND, model_name, txt, doc]).encode('utf-8')).hexdigest()
        return f'{self.SCORE_CACHE_KEY_PREFIX}{digest}'

    @classmethod
    def _get_candidate_texts(cls, txt, source, name_key, synonyms_key):
        """Name plus the synonyms closest in spelling to txt, capped to bound cross-encoder pairs."""
        texts = []
        seen = set()
        name = get(source, name_key)
        if isinstance(name, str) and name.strip():
            texts.append(name.strip())
            seen.add(name.strip().lower())
        synonyms = cls._get_synonyms(source, synonyms_key)
        candidates = []
        for synonym in synonyms:
            if synonym.strip() and synonym.strip().lower() not in seen:
                seen.add(synonym.strip().lower())
                candidates.append(synonym.strip())
        query = txt.strip().lower()
        candidates.sort(key=lambda syn: difflib.SequenceMatcher(None, query, syn.lower()).ratio(), reverse=True)
        return texts + candidates[:max(0, settings.RERANKER_MAX_SYNONYMS)]

    @staticmethod
    def _get_synonyms(source, synonyms_key):
        """Synonyms under the first key (or list of keys) present; items are strings or name dicts."""
        keys = synonyms_key if isinstance(synonyms_key, (list, tuple)) else compact([synonyms_key])
        synonyms = next((get(source, key) for key in keys if get(source, key)), None)
        # ES hits hold AttrList/AttrDict here, not list/dict.
        if not synonyms or isinstance(synonyms, (str, dict)) or not hasattr(synonyms, '__iter__'):
            return []
        result = []
        for synonym in synonyms:
            if not isinstance(synonym, str):
                synonym = None if get(synonym, 'retired') else get(synonym, 'name')
            if isinstance(synonym, str):
                result.append(synonym)
        return result

    def _get_activation_fn(self):
        """Return the score activation required by the configured reranker model."""
        model_name = self.model_name or self.default_model
        if isinstance(model_name, str) and self._is_sigmoid_model(model_name):
            return torch.nn.Sigmoid()
        return None

    @staticmethod
    def _is_sigmoid_model(model_name):
        return any(model_name == prefix or model_name.startswith(prefix)
                   for prefix in settings.RERANKER_SIGMOID_MODEL_PREFIXES)

    def _get_predict_kwargs(self):
        """Return extra kwargs for CrossEncoder.predict for the configured model."""
        activation_fn = self._get_activation_fn()
        if activation_fn is None:
            return {}
        return {'activation_fn': activation_fn}

    def _assign_score(self, hits, scores, score_key, order_results):
        score_key = score_key or self.SCORE_KEY
        key_to_set = score_key

        for hit, score in zip(hits, scores):
            key_to_set = f'search_meta.{score_key}' if has(hit, 'search_meta') else score_key
            set_(hit, key_to_set, float(score))
            set_(hit, 'search_meta.search_normalized_score', float(score) * 100)

        return self._order(hits, key_to_set) if order_results and key_to_set else hits

    @staticmethod
    def _order(hits, key_to_order):
        return sorted(hits, key=lambda hit: get(hit, key_to_order), reverse=True)

    @classmethod
    def _get_encoder_state(cls, model_name):
        if model_name and model_name != cls._get_default_model_name():
            return cls._get_custom_encoder_state(model_name)
        return cls._load_default_encoder_state()

    @classmethod
    def _get_custom_encoder_state(cls, model_name):
        """Return a bounded cached custom encoder to avoid repeated large-model loads."""
        now = time.time()
        with cls.CUSTOM_ENCODER_CACHE_LOCK:
            cls._evict_expired_custom_encoders(now)
            cached_encoder_state = cls.CUSTOM_ENCODER_CACHE.get(model_name)
            if cached_encoder_state:
                cls.CUSTOM_ENCODER_CACHE.move_to_end(model_name)
                cached_encoder_state['expires_at'] = now + cls._get_custom_encoder_cache_ttl()
                return cached_encoder_state
            load_lock = cls.CUSTOM_ENCODER_LOAD_LOCKS.setdefault(model_name, threading.Lock())

        with load_lock:
            with cls.CUSTOM_ENCODER_CACHE_LOCK:
                cls._evict_expired_custom_encoders(time.time())
                cached_encoder_state = cls.CUSTOM_ENCODER_CACHE.get(model_name)
                if cached_encoder_state:
                    cls.CUSTOM_ENCODER_CACHE.move_to_end(model_name)
                    cached_encoder_state['expires_at'] = time.time() + cls._get_custom_encoder_cache_ttl()
                    return cached_encoder_state

            loaded_encoder = cls._load_encoder(model_name)
            loaded_encoder_state = {
                'encoder': loaded_encoder,
                'predict_lock': threading.Lock(),
            }

            cached_encoder_state = None
            with cls.CUSTOM_ENCODER_CACHE_LOCK:
                cls._evict_expired_custom_encoders(time.time())
                cached_encoder_state = cls.CUSTOM_ENCODER_CACHE.get(model_name)
                if cached_encoder_state:
                    cls.CUSTOM_ENCODER_CACHE.move_to_end(model_name)
                    cached_encoder_state['expires_at'] = time.time() + cls._get_custom_encoder_cache_ttl()
                else:
                    cls._evict_custom_encoders_for_capacity()
                    # Cache size bounds cache references only; in-flight requests may still
                    # keep an evicted encoder alive briefly via their own instance state.
                    loaded_encoder_state['expires_at'] = time.time() + cls._get_custom_encoder_cache_ttl()
                    cls.CUSTOM_ENCODER_CACHE[model_name] = loaded_encoder_state

            if cached_encoder_state:
                del loaded_encoder
                del loaded_encoder_state
                cls._release_memory()
                return cached_encoder_state
            return loaded_encoder_state

    @staticmethod
    def _load_encoder(model_name):
        return CrossEncoder(model_name, device="cpu", max_length=Reranker.LOCAL_MAX_LENGTH)

    @staticmethod
    def _load_default_encoder_state():
        return {
            'encoder': settings.ENCODER,
            'predict_lock': Reranker.DEFAULT_ENCODER_PREDICT_LOCK,
        }

    @staticmethod
    def _get_source(data, source_attr, should_convert_source_to_dict):
        source = get(data, source_attr) if source_attr else data
        if should_convert_source_to_dict and source:
            source = dict(source)
        return source

    @classmethod
    def _get_custom_encoder_cache_size(cls):
        """Return the max number of custom encoders that may stay loaded per process."""
        return max(1, settings.RERANKER_CUSTOM_ENCODER_CACHE_SIZE)

    @classmethod
    def _get_custom_encoder_cache_ttl(cls):
        """Return the idle TTL for custom encoders in seconds."""
        return max(1, settings.RERANKER_CUSTOM_ENCODER_CACHE_TTL)

    @classmethod
    def _evict_custom_encoders_for_capacity(cls):
        """Evict least-recently-used custom encoders before loading another large model."""
        while len(cls.CUSTOM_ENCODER_CACHE) >= cls._get_custom_encoder_cache_size():
            cls.CUSTOM_ENCODER_CACHE.popitem(last=False)
            cls._release_memory()

    @classmethod
    def _evict_expired_custom_encoders(cls, now=None):
        """Remove expired custom encoders so idle large models do not stay resident forever."""
        now = now or time.time()
        expired_models = [
            model_name for model_name, cached_encoder_state in cls.CUSTOM_ENCODER_CACHE.items()
            if cached_encoder_state['expires_at'] <= now
        ]
        for model_name in expired_models:
            if cls.CUSTOM_ENCODER_CACHE.pop(model_name, None):
                cls._release_memory()

    @staticmethod
    def _release_memory():
        """Reclaim memory after the last cache reference to an evicted encoder has been dropped."""
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
