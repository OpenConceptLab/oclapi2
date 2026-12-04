import logging
import time
import uuid
from itertools import chain

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import models
from django_redis import get_redis_connection

from core.collections.models import Collection
from core.common.constants import SUPER_ADMIN_USER_ID, LIST_DEFAULT_LIMIT
from core.common.utils import get_export_service, to_int
from core.sources.models import Source

logger = logging.getLogger('oclapi')


class CountableRepoList(list):
    def count(self):
        return len(self)


class Repository:
    @classmethod
    def get(cls, criteria):
        """The lowest-id repository matching criteria: a Source before a Collection."""
        repo = Source.objects.filter(criteria).first()

        if not repo:
            repo = Collection.objects.filter(criteria).first()

        return repo

    @classmethod
    def get_base_querysets(cls, params, exclude_retired=True):
        sources = Source.get_base_queryset(params.copy())
        collections = Collection.get_base_queryset(params.copy())

        if exclude_retired:
            sources = sources.exclude(retired=True)
            collections = collections.exclude(retired=True)

        return sources, collections

    @classmethod
    def merge_querysets(cls, sources, collections, limit, page):
        total_count = sources.count() + collections.count()

        limit = to_int(limit, LIST_DEFAULT_LIMIT) or LIST_DEFAULT_LIMIT
        if limit > 1000:
            limit = LIST_DEFAULT_LIMIT
        window = to_int(page, 1) * limit

        windowed_sources = sources.order_by('-updated_at')[:window]
        windowed_collections = collections.order_by('-updated_at')[:window]
        merged = sorted(
            chain(windowed_sources, windowed_collections), key=lambda repo: repo.updated_at, reverse=True
        )
        return CountableRepoList(merged), total_count


class RepoCache:
    """
    Where a repository version's summary is kept, of its concepts or mappings: those its `prefix`, the version's cached
    lists' key, is for. The key holds two generations, the version's and the search index's, read before the summary is
    computed. Whatever makes it wrong removes one, so a copy still being computed lands on a key nobody reads. Nothing
    is saved while what it reads is changing. Every call here survives a cache that doesn't answer.
    """
    INDEX_GENERATION_KEY = 'repo_cache:index_generation'
    REFILLS_KEY = 'repo_cache:index_refills'  # a sorted set: each refill, by when saving may start again
    TIMEOUT = 60 * 60 * 24  # 1 day, as the lists'
    GENERATION_TIMEOUT = TIMEOUT * 7
    REFILL_TIMEOUT = 60 * 60 * 24  # a refill that died is given up on after this
    SETTLE_TIMEOUT = 10  # longer than the search index takes to show a write (1s refresh interval)

    def __init__(self, prefix):
        self.prefix = prefix
        self.generation_key = f'{prefix}summary:generation'  # under the prefix, so clearing the lists removes it
        self.settling_key = f'repo_cache:summary_settling:{prefix}'  # not under it, so that doesn't end the wait

    def get_key(self):
        """None when the summary can't be saved: the cache doesn't answer, or what the summary reads is changing"""
        try:
            generations = [self._get_generation(key) for key in (self.generation_key, self.INDEX_GENERATION_KEY)]
            if not all(generations) or self._is_changing():  # read last: a change starting after it drops a generation
                return None
        except Exception:  # pylint: disable=broad-except
            logger.warning('Could not read the repo cache', exc_info=True)
            return None
        return f'{self.prefix}summary:{":".join(generations)}'

    @staticmethod
    def get(key):
        try:
            return cache.get(key) if key else None
        except Exception:  # pylint: disable=broad-except
            logger.warning('Could not read the repo cache', exc_info=True)
            return None

    @classmethod
    def save(cls, key, summary):
        if key:
            cls._write(lambda: cache.set(key, summary, timeout=cls.TIMEOUT))

    def forget(self):
        """Drops the summary, and saves none until the search index shows what changed"""
        self._write(lambda: cache.set(self.settling_key, True, timeout=self.SETTLE_TIMEOUT))
        self._write(lambda: cache.delete(self.generation_key))

    @classmethod
    def start_index_refill(cls, refill):
        """Drops every summary, and saves none until end_index_refill(refill)"""
        cls._hold_saving(refill, cls.REFILL_TIMEOUT)

    @classmethod
    def end_index_refill(cls, refill):
        cls._hold_saving(refill, cls.SETTLE_TIMEOUT)

    @classmethod
    def _hold_saving(cls, refill, timeout):
        """A refill writes only its own entry, so refills that overlap can't change each other's"""
        def hold():
            connection = get_redis_connection('default')
            connection.zadd(cls.REFILLS_KEY, {refill: time.time() + timeout})
            connection.expire(cls.REFILLS_KEY, cls.REFILL_TIMEOUT)
        cls._write(hold)
        cls._write(lambda: cache.delete(cls.INDEX_GENERATION_KEY))

    def _is_changing(self):
        if cache.get(self.settling_key):
            return True
        return get_redis_connection('default').zcount(self.REFILLS_KEY, time.time(), '+inf') > 0

    @classmethod
    def _get_generation(cls, key):
        generation = cache.get(key)
        if generation is None:
            cache.add(key, uuid.uuid4().hex, timeout=cls.GENERATION_TIMEOUT)
            generation = cache.get(key)  # another request's, if it was first
        return generation

    @staticmethod
    def _write(write):
        try:
            write()
        except Exception:  # pylint: disable=broad-except
            logger.warning('Could not write to the repo cache', exc_info=True)


class RepoExternalExport(models.Model):
    class Meta:
        db_table = 'repo_external_exports'
        unique_together = ('resource_type', 'resource_id', 'key')

    key = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    file_path = models.CharField(max_length=512)

    resource_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    resource_id = models.PositiveIntegerField()
    resource = GenericForeignKey('resource_type', 'resource_id')

    created_by = models.ForeignKey(
        'users.UserProfile', default=SUPER_ADMIN_USER_ID, on_delete=models.SET_DEFAULT,
        related_name='%(app_label)s_%(class)s_related_created_by',
        related_query_name='%(app_label)s_%(class)ss_created_by',
    )
    updated_by = models.ForeignKey(
        'users.UserProfile', default=SUPER_ADMIN_USER_ID, on_delete=models.SET_DEFAULT,
        related_name='%(app_label)s_%(class)s_related_updated_by',
        related_query_name='%(app_label)s_%(class)ss_updated_by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def uri(self):
        return f"{self.resource.uri}export/{self.key}/"

    @property
    def file_url(self):
        return get_export_service().url_for(self.file_path)

    @property
    def filename(self):
        return self.file_path.split('/')[-1] if self.file_path else None

    @classmethod
    def upsert(cls, repo_version, key, file, user, description=None):  # pylint: disable=too-many-arguments
        instance = repo_version.external_exports.filter(key=key).first()
        is_create = instance is None

        file_path = repo_version.get_external_export_path(key, file.name)
        if instance and instance.file_path != file_path:
            get_export_service().remove(instance.file_path)

        get_export_service().upload(
            key=file_path, file_content=file,
            headers={'content-type': file.content_type},
            metadata={'ContentType': file.content_type}
        )

        if is_create:
            instance = cls(resource=repo_version, key=key, created_by=user)

        if description:
            instance.description = description

        instance.file_path = file_path
        instance.updated_by = user
        instance.save()
        return instance, is_create


class VersionChangelog(models.Model):
    JSON_FORMAT = 'json'
    MD_FORMAT = 'markdown'

    class Meta:
        db_table = 'version_changelogs'
        unique_together = ('version1_url', 'version2_url')
        constraints = [
            models.CheckConstraint(
                check=~models.Q(version1_url=models.F('version2_url')),
                name='version_changelog_version1_url_ne_version2_url',
            ),
        ]

    version1_url = models.TextField()
    version2_url = models.TextField()
    changelog = models.JSONField(default=dict)
    comparison = models.JSONField(default=dict)
    extras = models.JSONField(default=dict)

    created_by = models.ForeignKey(
        'users.UserProfile', default=SUPER_ADMIN_USER_ID, on_delete=models.SET_DEFAULT,
        related_name='%(app_label)s_%(class)s_related_created_by',
        related_query_name='%(app_label)s_%(class)ss_created_by',
    )
    updated_by = models.ForeignKey(
        'users.UserProfile', default=SUPER_ADMIN_USER_ID, on_delete=models.SET_DEFAULT,
        related_name='%(app_label)s_%(class)s_related_updated_by',
        related_query_name='%(app_label)s_%(class)ss_updated_by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def changelog_md(self):
        from core.sources.changelog_markdown import ChangelogMarkdownGenerator
        return ChangelogMarkdownGenerator(self.changelog).generate()

    @classmethod
    def find_or_build(cls, version1, version2):
        if version1.url == version2.url:
            raise ValueError('Cannot build a changelog between a version and itself.')
        return cls.objects.filter(
            version1_url=version1.url, version2_url=version2.url
        ).first() or cls(
            version1_url=version1.url, version2_url=version2.url,
            created_by=version2.created_by, updated_by=version2.updated_by
        )


class VersionChecksumMap(models.Model):  # persisted mnemonic->checksum map for one version
    class Meta:
        db_table = 'version_checksum_maps'

    version_url = models.TextField(unique=True)
    concepts_map = models.JSONField(default=dict)  # {'active': {mnemonic: {checksums, id}}, 'retired': {...}}
    mappings_map = models.JSONField(default=dict)
    extras = models.JSONField(default=dict)

    created_by = models.ForeignKey(
        'users.UserProfile', default=SUPER_ADMIN_USER_ID, on_delete=models.SET_DEFAULT,
        related_name='%(app_label)s_%(class)s_related_created_by',
        related_query_name='%(app_label)s_%(class)ss_created_by',
    )
    updated_by = models.ForeignKey(
        'users.UserProfile', default=SUPER_ADMIN_USER_ID, on_delete=models.SET_DEFAULT,
        related_name='%(app_label)s_%(class)s_related_updated_by',
        related_query_name='%(app_label)s_%(class)ss_updated_by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def find_or_build(cls, version, only=None):
        # only lets a caller that needs just one of concepts_map/mappings_map skip fetching and
        # JSON-decoding the other one, which can be many times larger.
        queryset = cls.objects.filter(version_url=version.url)
        if only:
            queryset = queryset.only(*only, 'updated_at')
        return queryset.first() or cls(
            version_url=version.url, created_by=version.created_by, updated_by=version.created_by
        )
