"""
Where releases' verbose summaries are kept. A summary's key holds two generations, its version's and the search index's,
read before it's computed. Whatever makes it wrong removes one, so a copy still being computed lands on a key nobody
reads. Every call here survives a cache that doesn't answer.
"""
import logging
import uuid

from django.core.cache import cache

logger = logging.getLogger('oclapi')

INDEX_GENERATION_KEY = 'repo_cache:index_generation'
RUNNING_REFILLS_KEY = 'repo_cache:index_refills'
SUMMARY_TIMEOUT = 60 * 60 * 24  # 1 day, as the lists'
GENERATION_TIMEOUT = SUMMARY_TIMEOUT * 7
REFILL_TIMEOUT = 60 * 60 * 24  # a refill that died is given up on after this
SETTLE_TIMEOUT = 10  # longer than the search index takes to show a write (1s refresh interval)
UNSETTLED = ''  # a generation under which nothing is saved


def get_key(prefix):
    """None when the summary can't be saved: the cache doesn't answer, or what the summary reads is changing"""
    try:
        generations = [_get_generation(_generation_key(prefix)), _get_generation(INDEX_GENERATION_KEY)]
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not read the summary cache', exc_info=True)
        return None
    return f'{prefix}summary:{":".join(generations)}' if all(generations) else None


def get(key):
    try:
        return cache.get(key) if key else None
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not read the summary cache', exc_info=True)
        return None


def save(key, summary):
    if key:
        _write(key, summary, SUMMARY_TIMEOUT)


def forget(prefix):
    """Drops a version's summary, and saves none until the search index shows what changed"""
    _write(_generation_key(prefix), UNSETTLED, SETTLE_TIMEOUT)


def start_index_refill():
    """Drops every summary, and saves none until the last running refill has ended"""
    try:
        cache.add(RUNNING_REFILLS_KEY, 0, timeout=REFILL_TIMEOUT)
        cache.incr(RUNNING_REFILLS_KEY)
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not write to the summary cache', exc_info=True)
    _write(INDEX_GENERATION_KEY, UNSETTLED, REFILL_TIMEOUT)


def end_index_refill():
    running = 0
    try:
        running = cache.decr(RUNNING_REFILLS_KEY)
        if running <= 0:
            cache.delete(RUNNING_REFILLS_KEY)
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not write to the summary cache', exc_info=True)
    _write(INDEX_GENERATION_KEY, UNSETTLED, REFILL_TIMEOUT if running > 0 else SETTLE_TIMEOUT)


def _generation_key(prefix):
    return f'{prefix}summary:generation'  # under the version's lists' prefix, so clearing those removes it


def _get_generation(key):
    generation = cache.get(key)
    if generation is None:
        cache.add(key, uuid.uuid4().hex, timeout=GENERATION_TIMEOUT)
        generation = cache.get(key)  # another request's, if it was first
    return generation


def _write(key, value, timeout):
    try:
        cache.set(key, value, timeout=timeout)
    except Exception:  # pylint: disable=broad-except
        logger.warning('Could not write to the summary cache', exc_info=True)
