"""
The guard a request-time evaluation (core.collections.evaluation) holds while it's open: whatever it writes to the
database is rolled back, so anything it would send elsewhere is refused. Tasks, cache writes, on_commit hooks and bulk
indexing raise in tests and are skipped in production, with an error logged; a single search index request raises in
both, as nothing can stand in for its answer. Reads from the search index get only the time the guard's deadline
leaves, with no retries. The guard is the calling thread's, so what sends from worker threads (bulk indexing) checks
it before they start. The settings use RefusingTransport for the search client, so this module imports nothing from
the apps.
"""
import logging
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings
from elastic_transport import Transport
from elastic_transport.client_utils import DEFAULT

logger = logging.getLogger(__name__)

_refusing = ContextVar('refusing_side_effects', default=None)  # while refusing: a function giving the deadline


class SideEffectRefused(Exception):
    pass


class DeadlineExceeded(Exception):
    """A search index read the guard's deadline left no time for, or that the index ended on its own timeout"""


def is_refusing():
    return _refusing.get() is not None


@contextmanager
def refusing_side_effects(deadline=lambda: None):
    """`deadline`: a function giving the time.monotonic() by which what's sent must end, if any"""
    token = _refusing.set(deadline)
    try:
        yield
    finally:
        _refusing.reset(token)


def refuse(kind, detail):
    """True when a side effect must not happen now, its caller skipping it; in tests it raises instead"""
    if not is_refusing():
        return False
    message = f'Refused during a request-time evaluation: {kind} {detail}'
    if getattr(settings, 'TEST_MODE', False):
        raise SideEffectRefused(message)
    logger.error(message)
    return True


SEARCH_READ_ENDPOINTS = (
    '_search', '_count', '_msearch', '_mget', '_search/scroll', '_field_caps', '_validate/query', '_termvectors',
    '_mtermvectors', '_search/template', '_msearch/template', '_analyze', '_explain')


def search_endpoint(target):
    """A search index request's endpoint: its first segment starting with _ (an index's name can't), with a scroll,
    template or query segment after it; '' for none"""
    segments = target.split('?')[0].strip('/').split('/')
    for index, segment in enumerate(segments):
        if segment.startswith('_'):
            following = segments[index + 1] if index + 1 < len(segments) else ''
            return f'{segment}/{following}' if following in ('scroll', 'template', 'query') else segment
    return ''


def is_search_read(method, target):
    """Whether a search index request only reads"""
    if method in ('GET', 'HEAD'):
        return True
    endpoint = search_endpoint(target)
    if method == 'DELETE':
        return endpoint == '_search/scroll'  # frees a scroll the reads opened
    return method == 'POST' and endpoint in SEARCH_READ_ENDPOINTS


def current_deadline():
    """The deadline (time.monotonic()) of the guard open here, if any"""
    deadline = _refusing.get()
    return deadline() if deadline else None


class RefusingTransport(Transport):
    """The search client's transport: while side effects are refused, a write raises and a read gets the time left"""

    def perform_request(self, method, target, **kwargs):  # pylint: disable=arguments-differ
        if not is_refusing():
            return super().perform_request(method, target, **kwargs)
        if not is_search_read(method, target) and refuse('search index write', f'{method} {target}'):
            raise SideEffectRefused(f'Refused during a request-time evaluation: {method} {target}')
        deadline = _refusing.get()()
        if deadline is None:
            return super().perform_request(method, target, **kwargs)
        left = deadline - time.monotonic()
        if left <= 0:
            raise DeadlineExceeded(f'{method} {target}')
        timeout = kwargs.get('request_timeout')
        kwargs.update(
            request_timeout=left if timeout in (None, DEFAULT) else min(timeout, left), max_retries=0,
            retry_on_timeout=False)
        is_search = search_endpoint(target) == '_search'
        if is_search:  # the index stops too, rather than answering after the client has gone
            target += f"{'&' if '?' in target else '?'}timeout={math.ceil(left * 1000)}ms"
        response = super().perform_request(method, target, **kwargs)
        if is_search and isinstance(response.body, dict) and response.body.get('timed_out'):
            raise DeadlineExceeded(f'{method} {target}: timed out')  # its hits would be only some of them
        return response
