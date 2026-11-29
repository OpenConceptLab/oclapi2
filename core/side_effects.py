"""
The guard a request-time evaluation (core.collections.evaluation) holds while it's open: whatever it writes to the
database is rolled back, so anything it would send elsewhere is refused. Tasks, cache writes, on_commit hooks and bulk
indexing raise in tests and are skipped in production, with an error logged; a single search index request raises in
both, as nothing can stand in for its answer. The guard is the calling thread's, so what sends from worker threads
(bulk indexing) checks it before they start. The settings use RefusingTransport for the search client, so this module
imports nothing from the apps.
"""
import logging
from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings
from elastic_transport import Transport

logger = logging.getLogger(__name__)

_refusing = ContextVar('refusing_side_effects', default=False)


class SideEffectRefused(Exception):
    pass


def is_refusing():
    return _refusing.get()


@contextmanager
def refusing_side_effects():
    token = _refusing.set(True)
    try:
        yield
    finally:
        _refusing.reset(token)


def refuse(kind, detail):
    """True when a side effect must not happen now, its caller skipping it; in tests it raises instead"""
    if not _refusing.get():
        return False
    message = f'Refused during a request-time evaluation: {kind} {detail}'
    if getattr(settings, 'TEST_MODE', False):
        raise SideEffectRefused(message)
    logger.error(message)
    return True


SEARCH_READ_ENDPOINTS = (
    '_search', '_count', '_msearch', '_mget', '_search/scroll', '_field_caps', '_validate/query', '_termvectors',
    '_mtermvectors', '_search/template', '_msearch/template', '_analyze')


def is_search_read(method, target):
    """Whether a search index request only reads"""
    path = target.split('?')[0].rstrip('/')
    if method in ('GET', 'HEAD'):
        return True
    if method == 'DELETE':
        return path.endswith('/_search/scroll')  # frees a scroll the reads opened
    return method == 'POST' and (
        any(path.endswith(f'/{endpoint}') for endpoint in SEARCH_READ_ENDPOINTS) or '/_explain/' in path)


class RefusingTransport(Transport):
    """The search client's transport: a write raises while side effects are refused"""

    def perform_request(self, method, target, **kwargs):  # pylint: disable=arguments-differ
        if not is_search_read(method, target) and refuse('search index write', f'{method} {target}'):
            raise SideEffectRefused(f'Refused during a request-time evaluation: {method} {target}')
        return super().perform_request(method, target, **kwargs)
