"""
Where releases' verbose summaries are kept. A summary's key holds two generations, its version's and the search index's,
read before it's computed. Whatever makes it wrong removes one, so a copy still being computed lands on a key nobody
reads. Nothing is saved while what it reads is changing. Every call here survives a cache that doesn't answer.
"""
import logging
import time
import uuid

from django.core.cache import cache
from django_redis import get_redis_connection

logger = logging.getLogger('oclapi')

INDEX_GENERATION_KEY = 'repo_cache:index_generation'
REFILLS_KEY = 'repo_cache:index_refills'  # a sorted set: each refill, by when saving may start again
SUMMARY_TIMEOUT = 60 * 60 * 24  # 1 day, as the lists'
GENERATION_TIMEOUT = SUMMARY_TIMEOUT * 7
REFILL_TIMEOUT = 60 * 60 * 24  # a refill that died is given up on after this
SETTLE_TIMEOUT = 10  # longer than the search index takes to show a write (1s refresh interval)


def get_key(prefix):
    """None when the summary can't be saved: the cache doesn't answer, or what the summary reads is changing"""
    try:
        generations = [_get_generation(_generation_key(prefix)), _get_generation(INDEX_GENERATION_KEY)]
        if not all(generations) or _is_changing(prefix):  # read last: a change starting after it drops a generation
            return None
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not read the summary cache', exc_info=True)
        return None
    return f'{prefix}summary:{":".join(generations)}'


def get(key):
    try:
        return cache.get(key) if key else None
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not read the summary cache', exc_info=True)
        return None


def save(key, summary):
    if key:
        _write(lambda: cache.set(key, summary, timeout=SUMMARY_TIMEOUT))


def forget(prefix):
    """Drops a version's summary, and saves none until the search index shows what changed"""
    _write(lambda: cache.set(_settling_key(prefix), True, timeout=SETTLE_TIMEOUT))
    _write(lambda: cache.delete(_generation_key(prefix)))


def start_index_refill(refill):
    """Drops every summary, and saves none until end_index_refill(refill)"""
    _hold_saving(refill, REFILL_TIMEOUT)


def end_index_refill(refill):
    _hold_saving(refill, SETTLE_TIMEOUT)


def _hold_saving(refill, timeout):
    """A refill writes only its own entry, so refills that overlap can't change each other's"""
    def hold():
        connection = get_redis_connection('default')
        connection.zadd(REFILLS_KEY, {refill: time.time() + timeout})
        connection.expire(REFILLS_KEY, REFILL_TIMEOUT)
    _write(hold)
    _write(lambda: cache.delete(INDEX_GENERATION_KEY))


def _is_changing(prefix):
    if cache.get(_settling_key(prefix)):
        return True
    return get_redis_connection('default').zcount(REFILLS_KEY, time.time(), '+inf') > 0


def _generation_key(prefix):
    return f'{prefix}summary:generation'  # under the version's lists' prefix, so clearing those removes it


def _settling_key(prefix):
    return f'repo_cache:summary_settling:{prefix}'  # not under it, so clearing those doesn't end the wait


def _get_generation(key):
    generation = cache.get(key)
    if generation is None:
        cache.add(key, uuid.uuid4().hex, timeout=GENERATION_TIMEOUT)
        generation = cache.get(key)  # another request's, if it was first
    return generation


def _write(write):
    try:
        write()
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not write to the summary cache', exc_info=True)
