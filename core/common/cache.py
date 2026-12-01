from django_redis import cache

from core.side_effects import refuse


class RefusingWrites:
    """A cache backend's writes are refused while a request-time evaluation is open (core.side_effects)"""
    WRITES = (
        'set', 'add', 'set_many', 'delete', 'delete_many', 'delete_pattern', 'clear', 'incr', 'decr', 'incr_version',
        'touch', 'expire', 'expire_at', 'pexpire', 'pexpire_at', 'persist', 'lock')


def _refusing(name):
    def refusing_write(self, *args, **kwargs):
        if refuse('cache write', f'{name} {args[0] if args else ""}'):
            return None
        return getattr(super(RefusingWrites, self), name)(*args, **kwargs)
    refusing_write.__name__ = name
    return refusing_write


for _name in RefusingWrites.WRITES:
    setattr(RefusingWrites, _name, _refusing(_name))


class RedisCache(RefusingWrites, cache.RedisCache):
    """django_redis's cache, refusing writes while a request-time evaluation is open"""
