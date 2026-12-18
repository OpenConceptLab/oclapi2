import json
from collections import Counter
from itertools import islice

from django.core.management import BaseCommand, CommandError
from django.db.models import Q

from core.common.constants import HEAD
from core.common.utils import id_batches
from core.sources.models import Source

FIELDS = ('active_concepts', 'active_mappings')
# printed even when 0, so a dry run after --apply can show that nothing is left to change
ZERO_TOTALS = ('versions', 'unchanged', 'stale', 'repaired', 'uncounted', 'skipped_processing')
BATCH_SIZE = 500


class Command(BaseCommand):
    help = ('Compares the stored active concept and mapping counts of source versions with their members, active and '
            'unretired, as the version lists count them, HEADs included with --include-heads. A dry run unless --apply '
            'is given, which recounts each stale version and clears its cached lists. Each stale version is reported '
            'as a JSON line, so a dry run with --only-zero is the read-only check that no source stores 0 while it '
            'has active members.')

    def add_arguments(self, parser):
        parser.add_argument('uris', nargs='*', help='Source version URIs')
        parser.add_argument('--all', action='store_true', help='Every active source version, by id')
        parser.add_argument('--apply', action='store_true', help='Recount the stale versions; without it, a dry run')
        parser.add_argument(
            '--include-heads', action='store_true', help="A source's HEAD counts too, not versions only")
        parser.add_argument('--only-zero', action='store_true', help='Only versions storing 0 concepts or 0 mappings')
        parser.add_argument('--start-after-id', type=int, default=0, help='--all: resume after this version id')
        parser.add_argument('--limit', type=int, help='--all: stop after this many versions')

    def handle(self, *args, **options):
        if bool(options['uris']) == options['all']:
            raise CommandError('Pass source version URIs, or --all')
        self.options = options
        self.totals = Counter({key: 0 for key in ZERO_TOTALS})
        mode = 'APPLY' if options['apply'] else 'DRY RUN'
        self.stdout.write(mode)
        for version in self.get_versions():
            self.check_version(version)
        self.stdout.write(f'{mode} done: {json.dumps(dict(self.totals), sort_keys=True)}')

    def get_versions(self):
        versions = Source.objects.filter(is_active=True)
        if not self.options['include_heads']:
            versions = versions.exclude(version=HEAD)
        if self.options['only_zero']:
            versions = versions.filter(Q(active_concepts=0) | Q(active_mappings=0))
        if self.options['all']:
            versions = versions.filter(id__gt=self.options['start_after_id'])
            limit = self.options['limit'] or None
            return islice(self.get_versions_in_batches(versions, min(BATCH_SIZE, limit or BATCH_SIZE)), limit)
        found = []
        for uri in self.options['uris']:
            version = versions.filter(uri=uri).first()
            if not version:
                raise CommandError(f'No source version to check at {uri}')
            found.append(version)
        return found

    @staticmethod
    def get_versions_in_batches(versions, batch_size):
        # batches by id, not .iterator(): a server-side cursor doesn't survive PgBouncer's transaction pooling
        for ids in id_batches(versions, batch_size):
            yield from versions.filter(id__in=ids).order_by('id')

    @staticmethod
    def get_actual_counts(version):
        # counted as the model counts it, so a HEAD counts its own concepts' and mappings' latest versions
        counted = Source(id=version.id, version=version.version)
        counted.set_active_concepts()
        counted.set_active_mappings()
        return {field: getattr(counted, field) for field in FIELDS}

    def check_version(self, version):
        self.totals['versions'] += 1
        if any(version._background_process_ids or []):  # pylint: disable=protected-access
            self.totals['skipped_processing'] += 1  # seeding or indexing, which counts it when done
            return
        stored = {field: getattr(version, field) for field in FIELDS}
        if all(count is None for count in stored.values()):  # its lists count through the join
            self.totals['uncounted'] += 1
            return
        actual = self.get_actual_counts(version)
        stale = [field for field in FIELDS if stored[field] is not None and stored[field] != actual[field]]
        if not stale:
            self.totals['unchanged'] += 1
            return
        self.totals['stale'] += 1
        self.stdout.write(json.dumps({
            'id': version.id, 'uri': version.uri, 'released': version.released,
            **{field: {'stored': stored[field], 'members': actual[field]} for field in stale}}, sort_keys=True))
        if self.options['apply']:
            for field in stale:
                getattr(version, f'update_{field.replace("active_", "")}_count')(sync=True)
            self.totals['repaired'] += 1
