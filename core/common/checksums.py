import heapq
import logging
import time
from collections import ChainMap

from django.apps import apps
from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from ocldev.checksum import Checksum as ChecksumBase
from pydash import get

from core.common.utils import chunks

logger = logging.getLogger('oclapi')


# Return only aggregate counts for changed resource groups.
SUMMARY_VERBOSITY = 0

# Include aggregate counts for resources that stayed the same.
SAME_STATS_VERBOSITY = 1

# Include resource IDs for new, removed, retired, and changed resources.
DIFF_RESOURCE_IDS_VERBOSITY = 2

# Include resource IDs for resources that stayed the same.
SAME_RESOURCE_IDS_VERBOSITY = 3

# Include expanded changelog fields such as names, descriptions, and previous values.
CHANGELOG_ENRICHMENT_VERBOSITY = 4

# Saved comparisons made by older rules are made again. 2: an added translation is a minor change. 3: a member is
# matched with its other side whether it's active or retired there.
COMPARE_RULES = 3


class ChecksumModel(models.Model):
    class Meta:
        abstract = True

    checksums = models.JSONField(null=True, blank=True, default=dict)

    STANDARD_CHECKSUM_KEY = 'standard'
    SMART_CHECKSUM_KEY = 'smart'

    def get_checksum_base(self, resource=None, data=None, checksum_type='standard'):
        resource_name = resource or self.__class__.__name__.lower()
        if resource_name == 'userprofile':
            resource_name = 'user'
        if resource_name == 'org':
            resource_name = 'organization'
        return ChecksumBase(resource_name, data or self, checksum_type)

    def get_checksums(self, queue=False, recalculate=False):
        _checksums = None
        if not recalculate and self.checksums and self.has_all_checksums():
            _checksums = self.checksums
        elif queue:
            self.queue_checksum_calculation()
            _checksums = self.checksums or {}
        else:
            self.set_checksums()
            _checksums = self.checksums
        return _checksums

    def queue_checksum_calculation(self):
        from core.common.tasks import calculate_checksums
        if get(settings, 'TEST_MODE', False):
            calculate_checksums(self.__class__.__name__, self.id)
            self.refresh_from_db()
        else:
            calculate_checksums.apply_async((self.__class__.__name__, self.id), queue='default', permanent=False)

    def has_all_checksums(self):
        return self.has_standard_checksum() and self.has_smart_checksum()

    def has_standard_checksum(self):
        return self.STANDARD_CHECKSUM_KEY in self.checksums if self.STANDARD_CHECKSUM_KEY else True

    def has_smart_checksum(self):
        return self.SMART_CHECKSUM_KEY in self.checksums if self.SMART_CHECKSUM_KEY else True

    def set_checksums(self, sync=True):
        if sync:
            self.checksums = self._calculate_checksums()
            self.__class__.objects.filter(id=self.id).update(checksums=self.checksums)
        else:
            self.queue_checksum_calculation()

    @property
    def checksum(self):
        """Returns the checksum of the model instance or standard only checksum."""
        _checksum = None
        if get(self, f'checksums.{self.STANDARD_CHECKSUM_KEY}'):
            _checksum = self.checksums[self.STANDARD_CHECKSUM_KEY]
        else:
            self.get_checksums()
            _checksum = self.checksums.get(self.STANDARD_CHECKSUM_KEY)
        return _checksum

    def get_all_checksums(self):
        checksums = {}
        if self.STANDARD_CHECKSUM_KEY:
            checksums[self.STANDARD_CHECKSUM_KEY] = self._calculate_standard_checksum()
        if self.SMART_CHECKSUM_KEY:
            checksums[self.SMART_CHECKSUM_KEY] = self._calculate_smart_checksum()
        return checksums

    def generate_checksum(self, checksum_type='standard'):
        checksum_base = self.get_checksum_base(checksum_type=checksum_type)
        return checksum_base.generate()

    @staticmethod
    def generate_checksum_from_many(resource, data, checksum_type='standard'):
        return ChecksumBase(resource, data, checksum_type).generate()

    def _calculate_standard_checksum(self):
        return self.generate_checksum('standard')

    def _calculate_smart_checksum(self):
        return self.generate_checksum('smart')

    def _calculate_checksums(self):
        return self.get_all_checksums()


class Checksum:
    @classmethod
    def generate(cls, obj):
        return ChecksumBase(None, obj).generate()


def get_map_id(resource_map, identity):
    """
    Look up a resource's db id in a {identity: {..., 'id': ...}} map by plain dict access.
    pydash.get's dotted-path parsing must NOT be used here (e.g. get(map, f'{identity}.id')) --
    it splits on every '.', so an identity that itself contains a literal dot (a common case for
    mnemonics such as ICD-10 codes like 'R63.6') gets misparsed as a nested path and silently
    resolves to None instead of the real id.
    """
    return (resource_map.get(identity) or {}).get('id')


def get_source_key(source_id, mnemonic):
    return f'{source_id}/{mnemonic}'


def get_concept_smart_checksum(concept, names):
    """A concept's smart checksum, as if these were its names."""
    data = {'concept_class': concept.concept_class, 'datatype': concept.datatype, 'retired': concept.retired}
    return ChecksumBase('concept', {**data, 'names': names}, 'smart').generate()


def is_added_translation(concept1, concept2):
    """
    Whether names in locales that concept1 had no name in are the only change from concept1 to concept2 that the smart
    checksum covers: without them, concept2's smart checksum is concept1's.
    """
    if not concept1 or not concept2:
        return False
    locales = {name.locale for name in concept1.names.all()}
    names = [name for name in concept2.names.all() if name.locale in locales]
    if len(names) == len(concept2.names.all()):
        return False
    return get_concept_smart_checksum(concept1, concept1.names.all()) == get_concept_smart_checksum(concept2, names)


def label_members(resource, *maps):
    """
    Relabels maps built by source: a member is labelled by its id, or by its address when the maps
    have that id from several sources. Returns the maps, the label of each source key, and the id and
    the source of each member labelled by its address.
    """
    from core.sources.models import Source
    keys = {key for _map in maps for group in ('active', 'retired') for key in _map[group]}
    source_ids = {}
    for key in keys:
        source_id, mnemonic = key.split('/', 1)
        source_ids.setdefault(mnemonic, set()).add(source_id)
    shared = {mnemonic for mnemonic, ids in source_ids.items() if len(ids) > 1}
    source_uris = {
        str(_id): uri for _id, uri in Source.objects.filter(
            id__in={_id for mnemonic in shared for _id in source_ids[mnemonic]}).values_list('id', 'uri')
    } if shared else {}

    labels, shared_members = {}, {}
    for key in keys:
        source_id, mnemonic = key.split('/', 1)
        labels[key] = mnemonic
        if mnemonic in shared:
            source_uri = source_uris.get(source_id)
            if not source_uri:  # a saved map can name a source deleted since
                labels[key] = key
                continue
            labels[key] = f'{source_uri}{resource}/{mnemonic}/'
            shared_members[labels[key]] = {'id': mnemonic, 'source': source_uri}

    maps = [
        {group: {labels[key]: info for key, info in _map[group].items()} for group in ('active', 'retired')}
        for _map in maps
    ]
    return maps, labels, shared_members


class ChecksumDiff:
    def __init__(  # pylint: disable=too-many-arguments
            self, resources1=None, resources2=None, resources1_map=None, resources2_map=None,
            identity='mnemonic', verbosity=0, labels=None, shared_members=None, resource=None, source_ids=None):
        self.resources1 = resources1  # older version resources (queryset; unused if resources1_map given)
        self.resources2 = resources2  # newer version resources (queryset; unused if resources2_map given)
        self.identity = identity
        self.verbosity = verbosity
        self.resource = resource  # 'concepts' or 'mappings'
        self.labels = labels  # of members from several sources, see label_members; None when they're from one
        self.shared_members = shared_members or {}
        self.source_ids = source_ids  # (older, newer) versions' repos, when members are labelled by id alone
        self.same_standard = {}
        self.same_smart = {}
        self.changed_smart = {}
        self.changed_standard = {}
        self.result = {}
        self.result_concise = {}
        self._resources1_map = get(resources1_map, 'active')
        self._resources1_map_retired = get(resources1_map, 'retired')
        self._resources2_map = get(resources2_map, 'active')
        self._resources2_map_retired = get(resources2_map, 'retired')
        self._resources1_set = None
        self._resources2_set = None
        self._retired1_set = None
        self._retired2_set = None
        self._retired = None
        self._unretired = None

    @staticmethod
    def build_map(resources, identity='mnemonic', by_source=False):
        resources = list(resources)
        ChecksumDiff._repair_incomplete_checksums(resources)

        active = {}
        retired = {}
        for resource in resources:
            target = retired if resource.retired else active
            key = get(resource, identity)
            target[get_source_key(resource.parent_id, key) if by_source else key] = {
                'checksums': resource.checksums,
                'id': resource.id
            }
        result = {'active': active, 'retired': retired}
        if by_source:
            result['by_source'] = True
        return result

    @staticmethod
    def _repair_incomplete_checksums(resources):
        """
        Batch-repair legacy resources with missing/incomplete checksums, instead of computing
        (and saving) them one at a time -- each of which would otherwise cost several N+1 queries
        (names/descriptions/parent_concepts/child_concepts for concepts, to/from_concept for
        mappings) plus its own UPDATE statement.
        """
        incomplete = [r for r in resources if not r.checksums or not r.has_all_checksums()]
        if not incomplete:
            return

        model = incomplete[0].__class__
        queryset = model.objects.filter(id__in=[r.id for r in incomplete])
        if model.__name__ == 'Concept':
            queryset = queryset.prefetch_related('names', 'descriptions', 'parent_concepts', 'child_concepts')
        elif model.__name__ == 'Mapping':
            queryset = queryset.select_related('to_concept', 'from_concept')

        to_repair = list(queryset)
        for resource in to_repair:
            resource.checksums = resource.get_all_checksums()
        to_repair.sort(key=lambda resource: resource.id)
        with transaction.atomic():
            # locked in id order first, as an import's index flags are, so the two can't deadlock on HEAD's rows
            list(model.objects.select_for_update().filter(
                id__in=[resource.id for resource in to_repair]).order_by('id').values_list('id', flat=True))
            model.objects.bulk_update(to_repair, ['checksums'], batch_size=500)

        repaired_by_id = {resource.id: resource.checksums for resource in to_repair}
        for resource in incomplete:
            if resource.id in repaired_by_id:
                resource.checksums = repaired_by_id[resource.id]

    @property
    def resources1_map(self):
        if self._resources1_map is not None:
            return self._resources1_map
        resources_map = self.build_map(self.resources1, self.identity)
        self._resources1_map = resources_map['active']
        self._resources1_map_retired = resources_map['retired']
        return self._resources1_map

    @property
    def resources1_map_retired(self):
        if self._resources1_map_retired is not None:
            return self._resources1_map_retired
        resources_map = self.build_map(self.resources1, self.identity)
        self._resources1_map = resources_map['active']
        self._resources1_map_retired = resources_map['retired']
        return self._resources1_map_retired

    @property
    def resources2_map(self):
        if self._resources2_map is not None:
            return self._resources2_map
        resources_map = self.build_map(self.resources2, self.identity)
        self._resources2_map = resources_map['active']
        self._resources2_map_retired = resources_map['retired']
        return self._resources2_map

    @property
    def resources2_map_retired(self):
        if self._resources2_map_retired is not None:
            return self._resources2_map_retired
        resources_map = self.build_map(self.resources2, self.identity)
        self._resources2_map = resources_map['active']
        self._resources2_map_retired = resources_map['retired']
        return self._resources2_map_retired

    @property
    def resources1_set(self):
        if self._resources1_set is not None:
            return self._resources1_set
        self._resources1_set = set(self.resources1_map.keys())
        return self._resources1_set

    @property
    def resources2_set(self):
        if self._resources2_set is not None:
            return self._resources2_set
        self._resources2_set = set(self.resources2_map.keys())
        return self._resources2_set

    @property
    def retired1_set(self):
        """Members retired in the older version. One that is also active there is active."""
        if self._retired1_set is None:
            self._retired1_set = {key for key in self.resources1_map_retired if key not in self.resources1_set}
        return self._retired1_set

    @property
    def retired2_set(self):
        """Members retired in the newer version. One that is also active there is active."""
        if self._retired2_set is None:
            self._retired2_set = {key for key in self.resources2_map_retired if key not in self.resources2_set}
        return self._retired2_set

    @property
    def members1(self):
        """Every member of the older version, active or retired, read without copying the maps"""
        return ChainMap(self.resources1_map, self.resources1_map_retired)

    @property
    def members2(self):
        """Every member of the newer version, active or retired, read without copying the maps"""
        return ChainMap(self.resources2_map, self.resources2_map_retired)

    @property
    def new(self):
        """Members of the newer version only, retired or not"""
        members2 = self.members2
        return {
            key: members2[key] for keys in (self.resources2_set, self.retired2_set)
            for key in keys - self.resources1_set - self.retired1_set}

    @property
    def deleted(self):
        """Members of the older version only, retired or not"""
        members1 = self.members1
        return {
            key: members1[key] for keys in (self.resources1_set, self.retired1_set)
            for key in keys - self.resources2_set - self.retired2_set}

    @property
    def retired(self):
        """Active in the older version, retired in the newer"""
        if self._retired is None:
            self._retired = {key: self.resources2_map_retired[key] for key in self.retired2_set & self.resources1_set}
        return self._retired

    @property
    def unretired(self):
        """Retired in the older version, active in the newer"""
        if self._unretired is None:
            self._unretired = {key: self.resources2_map[key] for key in self.retired1_set & self.resources2_set}
        return self._unretired

    @property
    def common(self):
        """Active in both versions, or retired in both: changed or the same"""
        common = {key: self.resources2_map[key] for key in self.resources1_set & self.resources2_set}
        common.update((key, self.resources2_map_retired[key]) for key in self.retired1_set & self.retired2_set)
        return common

    @property
    def is_verbose(self):
        # include same stats, count only
        return self.verbosity >= SAME_STATS_VERBOSITY

    @property
    def is_very_verbose(self):
        # include IDS of new/changed/removed/retired
        return self.verbosity >= DIFF_RESOURCE_IDS_VERBOSITY

    @property
    def is_very_very_verbose(self):
        # include IDS of same
        return self.verbosity >= SAME_RESOURCE_IDS_VERBOSITY

    @property
    def include_same_stats(self):
        return self.is_verbose

    @property
    def include_same_details(self):
        return self.is_very_very_verbose

    def populate_diff_from_common(self):
        members1 = self.members1
        for key, info in self.common.items():
            checksums1 = members1[key]['checksums']
            checksums2 = info['checksums']
            if checksums1['smart'] != checksums2['smart']:
                self.changed_smart[key] = info
            elif checksums1['standard'] != checksums2['standard']:
                self.changed_standard[key] = info
            elif self.include_same_stats and checksums1['smart'] == checksums2['smart']:
                self.same_smart[key] = info
            elif self.include_same_stats and checksums1['standard'] == checksums2['standard']:
                self.same_standard[key] = info
        if self.resource == 'concepts':
            self.move_added_translations_to_minor()

    def move_added_translations_to_minor(self):
        """
        A concept that only gained names in locales it had no name in (a translation) is a minor change, though its
        smart checksum, which covers its fully specified names in every locale, changed.
        """
        from core.concepts.models import Concept
        for batch in chunks(list(self.changed_smart), 1000):
            ids = {key: (get_map_id(self.members1, key), self.changed_smart[key]['id']) for key in batch}
            concepts = Concept.objects.only('id', 'concept_class', 'datatype', 'retired').prefetch_related(
                'names').in_bulk({_id for pair in ids.values() for _id in pair})
            for key, (id1, id2) in ids.items():
                if is_added_translation(concepts.get(id1), concepts.get(id2)):
                    self.changed_standard[key] = self.changed_smart.pop(key)

    def get_struct(self, values, is_same=False):
        """
        Return either a simple count or a detailed structure for a diff group.

        Changed groups include resource IDs at verbosity>=2, while unchanged
        groups only include resource IDs at verbosity>=3 to keep lower
        verbosity responses compact.
        """
        total = len(values or [])
        include_ids = self.is_very_very_verbose if is_same else self.is_very_verbose
        if include_ids:
            if values:
                return {'total': total, self.identity: list(values.keys())}
            return total

        return total

    def prepare(self):
        self.result = {
            'new': self.get_struct(self.new),
            'removed': self.get_struct(self.deleted),
            'changed_total': len(self.retired) + len(self.unretired) + len(self.changed_standard) + len(
                self.changed_smart),
            'changed_retired': self.get_struct(self.retired),
            'changed_unretired': self.get_struct(self.unretired),
            'changed_major': self.get_struct(self.changed_smart),
            'changed_minor': self.get_struct(self.changed_standard),
        }
        if self.include_same_stats:
            self.result['same_total'] = len(self.same_standard or []) + len(self.same_smart or [])
            self.result['same_minor'] = self.get_struct(self.same_standard, True)
            self.result['same_major'] = self.get_struct(self.same_smart, True)

    def set_concise_result(self):
        self.result_concise = {
            key: value['total'] if isinstance(value, dict) else value
            for key, value in self.result.items() if not key.startswith('same_')}

    def process(self, refresh=False):
        if refresh:
            self.result = {}
        if self.result:
            return self.result

        self.populate_diff_from_common()
        self.prepare()

        return self.result

    def pretty_print_dict(self, d, indent=0):  # pragma: no cover
        res = ""
        for k, v in d.items():
            res += "\t" * indent + str(k) + "\n"
            if isinstance(v, dict):
                res += self.pretty_print_dict(v, indent + 1)
            else:
                res += "\t" * (indent + 1) + str(v) + "\n"
        return res

    def print(self):
        print(self.pretty_print_dict(self.result))

    def get_label(self, source_id, mnemonic, diff_key=None):
        """What a member is called in this diff. None when it isn't a member of the version a diff key's rows are
        from: the older one for removed"""
        if self.labels is None:
            repo_id = self.source_ids[0 if diff_key == 'removed' else 1] if self.source_ids else None
            return mnemonic if None in (repo_id, source_id) or source_id == repo_id else None
        return self.labels.get(get_source_key(source_id, mnemonic))

    def get_member_summary(self, label):
        """A member's id, and its source when the id alone doesn't tell it apart."""
        return self.shared_members.get(label) or {'id': label}

    def get_row_summary(self, diff_key, label):
        """A member's summary in a diff key's rows, retired when it is in the version they show: the older one for
        removed"""
        summary = {**self.get_member_summary(label)}
        if label not in (self.resources1_map if diff_key == 'removed' else self.resources2_map):
            summary['retired'] = True
        return summary

    def get_db_id_for(self, diff_key, identity):
        """Return the concrete resource DB id represented by a changelog diff key."""
        if diff_key == 'removed':
            db_id = get_map_id(self.members1, identity)
        else:
            db_id = get_map_id(self.members2, identity) or get_map_id(self.members1, identity)

        if not db_id:
            raise KeyError(f'Unable to resolve DB id for {diff_key}:{identity}')

        return db_id


class ChecksumChangelog:
    CONCEPTS_BATCH_SIZE = 1000
    DIFF_KEYS = ('new', 'removed', 'changed_retired', 'changed_unretired', 'changed_major', 'changed_minor')
    CHANGED_KEYS = ('changed_retired', 'changed_unretired', 'changed_major', 'changed_minor')  # with prev_* details
    MAPPING_SUMMARY_FIELDS = (
        'id', 'mnemonic', 'map_type', 'external_id', 'from_concept_code', 'to_concept_code', 'from_source_url',
        'to_source_url', 'from_source', 'from_concept__mnemonic', 'from_concept__versioned_object_id',
        'from_concept__parent_id', 'to_concept__mnemonic', 'retired',
    )

    def __init__(self, concepts_diff, mappings_diff, identity='mnemonic', verbosity=0):  # pylint: disable=too-many-arguments
        self.concepts_diff = concepts_diff
        self.mappings_diff = mappings_diff
        self.identity = identity
        self.verbosity = verbosity
        self.result = {}
        self.enrichment_skipped = False

    def get_diff_size(self):
        return sum(
            len(entry[self.identity])
            for diff in (self.concepts_diff, self.mappings_diff)
            for entry in (diff.result.get(key) for key in self.DIFF_KEYS)
            if isinstance(entry, dict)
        )

    def _get_from_concept_label(self, mapping, diff_key):
        """The label that the mapping's from concept has in the concepts' diff, for a row of this diff key."""
        code = get(mapping, 'from_concept_code') or get(mapping, 'from_concept.mnemonic')
        if not code:
            return None
        source_id = get(mapping, 'from_concept.parent_id') or get(mapping, 'from_source_id')
        return self.concepts_diff.get_label(source_id, code, diff_key)

    def get_mapping_summary(self, mapping, mapping_id, v1_mapping=None):
        summary = {
            **self.mappings_diff.get_member_summary(mapping_id),
            'from_concept': mapping.from_concept_code or get(mapping.from_concept, 'mnemonic'),
            'from_source': mapping.from_source_url,
            'to_concept': mapping.to_concept_code or get(mapping.to_concept, 'mnemonic'),
            'to_source': mapping.to_source_url,
            'map_type': mapping.map_type,
        }
        if mapping.retired:
            summary['retired'] = True
        if self.verbosity >= CHANGELOG_ENRICHMENT_VERBOSITY and not self.enrichment_skipped:
            summary['external_id'] = getattr(mapping, 'external_id', None)
            if v1_mapping is not None:
                summary['prev_to_concept'] = (
                    v1_mapping.to_concept_code or get(v1_mapping.to_concept, 'mnemonic')
                )
                summary['prev_to_source'] = v1_mapping.to_source_url
                summary['prev_map_type'] = v1_mapping.map_type
        return summary

    def _collect_v1_v2_ids(self, diff, diff_obj):
        """For each mnemonic in each category, collect the v2 and v1 DB ids needed for enrichment."""
        ids = set()
        for key in diff:
            entry = diff[key]
            if not isinstance(entry, dict):
                continue
            for mnemonic in entry[self.identity]:
                db_id = diff_obj.get_db_id_for(key, mnemonic)
                if db_id:
                    ids.add(db_id)
                if key in self.CHANGED_KEYS:
                    v1_id = get_map_id(diff_obj.members1, mnemonic)
                    if v1_id and v1_id != db_id:
                        ids.add(v1_id)
        return ids

    def _get_concepts_cache(self, key, mnemonics, enriched):
        """Fetch one batch of concepts (and their v1 state) with names, and descriptions when enriched."""
        from core.concepts.models import Concept
        ids = self._collect_v1_v2_ids({key: {self.identity: mnemonics}}, self.concepts_diff)
        parents = {}
        cache = {}
        prefetch = ('names', 'descriptions') if enriched else ('names',)
        for concept in Concept.objects.filter(id__in=ids).prefetch_related(*prefetch):
            if concept.parent_id not in parents:
                parents[concept.parent_id] = concept.parent
            concept.parent = parents[concept.parent_id]
            cache[concept.id] = concept
        return cache

    def _get_mapping_db_ids(self, key, mnemonics, enriched):
        """The db ids of one batch of diff'd mappings, plus their v1 ids for prev_* when enriched."""
        ids = set()
        for mnemonic in mnemonics:
            db_id = self.mappings_diff.get_db_id_for(key, mnemonic)
            if db_id:
                ids.add(db_id)
            if enriched and key in self.CHANGED_KEYS:
                v1_id = get_map_id(self.mappings_diff.members1, mnemonic)
                if v1_id and v1_id != db_id:
                    ids.add(v1_id)
        return ids

    def _get_mappings_cache(self, ids):
        """Fetch one batch of mappings with only the fields the summary uses."""
        from core.mappings.models import Mapping
        return {
            mapping.id: mapping
            for batch in chunks(sorted(ids), 5000)
            for mapping in Mapping.objects.filter(id__in=batch).select_related(
                'from_concept', 'to_concept').only(*self.MAPPING_SUMMARY_FIELDS)
        }

    @staticmethod
    def _get_display_names(concept_ids):
        """Display names of one batch of concepts, with their names prefetched and their sources loaded once."""
        from core.concepts.models import Concept
        parents = {}
        display_names = {}
        for concept in Concept.objects.filter(id__in=concept_ids).prefetch_related('names'):
            if concept.parent_id not in parents:
                parents[concept.parent_id] = concept.parent
            concept.parent = parents[concept.parent_id]
            display_name = concept.display_name
            display_names[concept.id] = display_name.replace('"', "'") if display_name else display_name
        return display_names

    def _get_new_changed_only_concept_ids(self, mappings_cache, same_concept_ids, changed_only, diff_key):
        concept_ids = set()
        for mapping in mappings_cache.values():
            label = self._get_from_concept_label(mapping, diff_key)
            if mapping.from_concept_id and label in same_concept_ids and label not in changed_only:
                concept_ids.add(mapping.from_concept_id)
        return concept_ids

    def _build_mapping_diff_index(self, diff_keys):
        """
        Group every new/removed/changed mapping by its from_concept's versioned_object_id, as
        (mnemonic, db id) pairs only: the mappings themselves are fetched per concept batch.
        """
        from core.mappings.models import Mapping
        index = {}
        for key in diff_keys:
            diff = self.mappings_diff.result.get(key, False)
            if not isinstance(diff, dict):
                continue
            mnemonics_by_id = {}
            for mnemonic in diff[self.identity]:
                db_id = self.mappings_diff.get_db_id_for(key, mnemonic)
                if db_id:
                    mnemonics_by_id.setdefault(db_id, []).append(mnemonic)
            for batch in chunks(sorted(mnemonics_by_id), 5000):
                for mapping_id, versioned_object_id in Mapping.objects.filter(id__in=batch).values_list(
                        'id', 'from_concept__versioned_object_id'):
                    if versioned_object_id:
                        index.setdefault(versioned_object_id, {}).setdefault(key, []).extend(
                            (mnemonic, mapping_id) for mnemonic in mnemonics_by_id[mapping_id])
        return index

    @staticmethod
    def _names_list(concept):
        return [
            {
                'external_id': n.external_id,
                'name': n.name,
                'type': n.type,
                'locale': n.locale,
                'locale_preferred': n.locale_preferred,
            }
            for n in concept.names.all()
        ]

    @staticmethod
    def _descriptions_list(concept):
        return [
            {'external_id': d.external_id, 'description': d.name, 'type': d.type, 'locale': d.locale}
            for d in concept.descriptions.all()
        ]

    def _v1_mapping_for(self, mnemonic, mapping_db_id, mappings_cache):
        """Look up the v1 mapping instance for a changed mapping (for prev_* fields)."""
        v1_id = get_map_id(self.mappings_diff.members1, mnemonic)
        if v1_id and v1_id != mapping_db_id:
            return mappings_cache.get(v1_id)
        return None

    @staticmethod
    def _set_shared_member_urls(model_name, diff, sections):
        """The addresses of the compared revisions, for members that their id alone doesn't open."""
        ids = {}
        for key, section in sections.items():
            for label in section:
                if label in diff.shared_members:
                    prev_id = get_map_id(diff.members1, label) if key.startswith('changed_') else None
                    ids[(key, label)] = {'version_url': diff.get_db_id_for(key, label), 'prev_version_url': prev_id}
        if not ids:
            return

        uris = {}
        model = apps.get_model(f'{model_name.lower()}s', model_name)
        for batch in chunks(sorted({_id for urls in ids.values() for _id in urls.values() if _id}), 5000):
            uris.update(model.objects.filter(id__in=batch).values_list('id', 'uri'))
        for (key, label), urls in ids.items():
            sections[key][label].update({field: uris[_id] for field, _id in urls.items() if _id in uris})

    def process(self):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        concepts_result = {}
        mappings_result = {}
        traversed_mappings = set()
        traversed_concepts = set()
        diff_keys = self.DIFF_KEYS
        include_changelog_enrichment = self.verbosity >= CHANGELOG_ENRICHMENT_VERBOSITY
        if include_changelog_enrichment and self.get_diff_size() > settings.CHANGELOG_ENRICHMENT_MAX_RESOURCES:
            include_changelog_enrichment = False
            self.enrichment_skipped = True

        mapping_diff_index = self._build_mapping_diff_index(diff_keys)

        for key in diff_keys:  # pylint: disable=too-many-nested-blocks
            diff = self.concepts_diff.result.get(key, False)
            if isinstance(diff, dict):
                section_summary = {}
                for batch in chunks(diff[self.identity], self.CONCEPTS_BATCH_SIZE):
                    concepts_cache = self._get_concepts_cache(key, batch, include_changelog_enrichment)
                    batch_mapping_diffs = {}
                    for concept in concepts_cache.values():
                        for mapping_diff_key, entries in mapping_diff_index.get(
                                concept.versioned_object_id, {}).items():
                            batch_mapping_diffs.setdefault(mapping_diff_key, []).extend(
                                mnemonic for mnemonic, _ in entries)
                    mappings_cache = self._get_mappings_cache({
                        _id for mapping_diff_key, mnemonics in batch_mapping_diffs.items()
                        for _id in self._get_mapping_db_ids(
                            mapping_diff_key, mnemonics, include_changelog_enrichment)})
                    for concept_id in batch:
                        if concept_id in traversed_concepts:
                            continue
                        traversed_concepts.add(concept_id)
                        concept_db_id = self.concepts_diff.get_db_id_for(key, concept_id)
                        concept = concepts_cache.get(concept_db_id)
                        concept_display_name = get(concept, 'display_name')
                        if concept_display_name:
                            concept_display_name = concept_display_name.replace('"', "'")
                        summary = {
                            **self.concepts_diff.get_row_summary(key, concept_id),
                            'display_name': concept_display_name
                        }
                        if include_changelog_enrichment and concept:
                            summary['concept_class'] = getattr(concept, 'concept_class', None)
                            summary['datatype'] = getattr(concept, 'datatype', None)
                            summary['names'] = self._names_list(concept)
                            summary['descriptions'] = self._descriptions_list(concept)
                            if key in self.CHANGED_KEYS:
                                v1_id = get_map_id(self.concepts_diff.members1, concept_id)
                                if v1_id and v1_id != concept_db_id:
                                    v1_concept = concepts_cache.get(v1_id)
                                    if v1_concept:
                                        summary['prev_names'] = self._names_list(v1_concept)
                                        summary['prev_descriptions'] = self._descriptions_list(v1_concept)
                                        summary['prev_concept_class'] = getattr(v1_concept, 'concept_class', None)
                                        summary['prev_datatype'] = getattr(v1_concept, 'datatype', None)
                        mappings_diff_summary = {}
                        for mapping_diff_key, entries in mapping_diff_index.get(
                                get(concept, 'versioned_object_id'), {}).items():
                            for mnemonic, mapping_db_id in entries:
                                mapping = mappings_cache.get(mapping_db_id)
                                if mapping is None or mnemonic in traversed_mappings:
                                    continue
                                if mapping_diff_key not in mappings_diff_summary:
                                    mappings_diff_summary[mapping_diff_key] = []
                                v1_mapping = None
                                if (
                                    include_changelog_enrichment and
                                    mapping_diff_key in self.CHANGED_KEYS
                                ):
                                    v1_mapping = self._v1_mapping_for(mnemonic, mapping.id, mappings_cache)
                                mappings_diff_summary[mapping_diff_key].append(
                                    self.get_mapping_summary(mapping, mnemonic, v1_mapping=v1_mapping)
                                )
                                traversed_mappings.add(mnemonic)
                        if mappings_diff_summary:
                            summary['mappings'] = mappings_diff_summary
                        section_summary[concept_id] = summary
                if section_summary:
                    concepts_result[key] = section_summary
        # Read the raw same_standard/same_smart dicts directly rather than the exposed
        # result['same_minor']/result['same_major'] -- those are only populated with full
        # id lists at verbosity>=SAME_RESOURCE_IDS_VERBOSITY, which for a large source means
        # materializing (and persisting) a near-total dump of unchanged concept mnemonics.
        same_concept_ids = {
            *self.concepts_diff.same_standard.keys(),
            *self.concepts_diff.same_smart.keys(),
        }
        for key in diff_keys:  # pylint: disable=too-many-nested-blocks
            diff = self.mappings_diff.result.get(key, False)
            if isinstance(diff, dict):
                section_summary = {}
                for batch in chunks(diff[self.identity], self.CONCEPTS_BATCH_SIZE):
                    batch = [mapping_id for mapping_id in batch if mapping_id not in traversed_mappings]
                    mappings_cache = self._get_mappings_cache(
                        self._get_mapping_db_ids(key, batch, include_changelog_enrichment))
                    display_names = self._get_display_names(self._get_new_changed_only_concept_ids(
                        mappings_cache, same_concept_ids, concepts_result.get('changed_mappings_only', {}), key))
                    for mapping_id in batch:
                        if mapping_id in traversed_mappings:
                            continue
                        traversed_mappings.add(mapping_id)
                        mapping_db_id = self.mappings_diff.get_db_id_for(key, mapping_id)
                        mapping = mappings_cache.get(mapping_db_id)
                        if mapping is None:  # deleted since its version's checksum map was saved
                            section_summary[mapping_id] = self.mappings_diff.get_row_summary(key, mapping_id)
                            continue
                        v1_mapping = None
                        if include_changelog_enrichment and key in self.CHANGED_KEYS:
                            v1_mapping = self._v1_mapping_for(mapping_id, mapping_db_id, mappings_cache)
                        mapping_summary = self.get_mapping_summary(mapping, mapping_id, v1_mapping=v1_mapping)
                        from_concept_label = self._get_from_concept_label(mapping, key)
                        if from_concept_label and from_concept_label in same_concept_ids:
                            changed_only = concepts_result.setdefault('changed_mappings_only', {})
                            if from_concept_label not in changed_only:
                                changed_only[from_concept_label] = {
                                    **self.concepts_diff.get_row_summary('changed_mappings_only', from_concept_label),
                                    'display_name': display_names.get(mapping.from_concept_id),
                                    'mappings': {}
                                }
                            changed_only[from_concept_label]['mappings'].setdefault(key, []).append(mapping_summary)
                        else:
                            section_summary[mapping_id] = mapping_summary
                if section_summary:
                    mappings_result[key] = section_summary
        self._set_shared_member_urls('Concept', self.concepts_diff, concepts_result)
        self._set_shared_member_urls('Mapping', self.mappings_diff, mappings_result)
        self.result = {
            'concepts': concepts_result,
            'mappings': mappings_result,
        }


def summarize_changelog(result, limit):
    """
    A changelog cut to the first `limit` rows of each section, for callers that can't take every changed member (a
    large release's changelog is tens of megabytes). The rows kept are the first by id, shorter ids first (the order
    a saved changelog's JSON comes back in, so a changelog just computed and a saved one give the same rows).
    `meta.summary` keeps how many each section had, and a concept row whose own mapping changes were cut says how many
    it had in `mapping_counts`.
    """
    counts = {}
    summary = {}
    for resource in ('concepts', 'mappings'):
        counts[resource] = {}
        summary[resource] = {}
        for section, rows in (result.get(resource) or {}).items():
            counts[resource][section] = len(rows)
            first = heapq.nsmallest(limit, rows, key=lambda label: (len(label), label))
            summary[resource][section] = {label: _summarize_changelog_row(rows[label], limit) for label in first}
    return {**result, **summary, 'meta': {**result.get('meta', {}), 'summary': {'limit': limit, **counts}}}


def _summarize_changelog_row(row, limit):
    nested = row.get('mappings')
    if not isinstance(nested, dict) or all(len(mappings) <= limit for mappings in nested.values()):
        return row
    return {
        **row,
        'mappings': {category: mappings[:limit] for category, mappings in nested.items()},
        'mapping_counts': {category: len(mappings) for category, mappings in nested.items()},
    }


class VersionCompareMixin:
    MD_FORMAT = 'markdown'
    JSON_FORMAT = 'json'
    PERSIST_CHANGELOG = True  # expansions are too dynamic/rebuilt-in-place to persist; see Expansion override
    COMPARES_HEAD_AS_NEWEST = True  # whatever its date; not for expansions, see Expansion override
    COMPARES_BY_SOURCE = False  # by id and source, where members come from several sources and can share an id

    @classmethod
    def get_checksum_map(cls, version, resource):
        queryset = getattr(version, f'get_{resource}_queryset')().only('mnemonic', 'checksums', 'retired', 'parent')
        if not cls.PERSIST_CHANGELOG:
            return ChecksumDiff.build_map(queryset, by_source=cls.COMPARES_BY_SOURCE)

        from core.repos.models import VersionChecksumMap
        field = f'{resource}_map'
        cached = VersionChecksumMap.find_or_build(version, only=[field])
        is_stale = bool(
            cached.pk and version.is_head and version.last_child_update and cached.updated_at
            and version.last_child_update > cached.updated_at
        )
        existing = None if is_stale else getattr(cached, field)
        if not existing or (cls.COMPARES_BY_SOURCE and not existing.get('by_source')):
            existing = ChecksumDiff.build_map(queryset, by_source=cls.COMPARES_BY_SOURCE)
            setattr(cached, field, existing)
            cached.save()
        return existing

    @classmethod
    def get_diff(cls, version1, version2, resource, verbosity):
        maps = [cls.get_checksum_map(version, resource) for version in (version1, version2)]
        labels, shared_members, source_ids = None, None, None
        if cls.COMPARES_BY_SOURCE:
            maps, labels, shared_members = label_members(resource, *maps)
        else:  # a repo version's members are its repo's
            source_ids = tuple(get(version, 'head.id') for version in (version1, version2))
        diff = ChecksumDiff(
            resources1_map=maps[0], resources2_map=maps[1], verbosity=verbosity,
            labels=labels, shared_members=shared_members, resource=resource, source_ids=source_ids)
        diff.process()
        return diff

    @classmethod
    def find_or_build_changelog(cls, version1, version2):
        from core.repos.models import VersionChangelog
        changelog = VersionChangelog.find_or_build(version1, version2)
        extras = changelog.extras or {}
        if (cls.COMPARES_BY_SOURCE and not extras.get('by_source')) or extras.get('rules') != COMPARE_RULES:
            # what was saved compared by id alone, or by older rules
            changelog.changelog, changelog.comparison = {}, {}
            changelog.extras = {
                **extras, 'rules': COMPARE_RULES, **({'by_source': True} if cls.COMPARES_BY_SOURCE else {})}
        return changelog

    @classmethod
    def compare(cls, version1, version2, verbosity=0):
        """
        version1 is the older version
        version2 is the newer version
        """
        concepts_diff = cls.get_diff(version1, version2, 'concepts', verbosity)
        mappings_diff = cls.get_diff(version1, version2, 'mappings', verbosity)
        return VersionCompareMixin.get_compare_result(concepts_diff, mappings_diff, version1, version2)

    @staticmethod
    def get_compare_result(concepts_diff, mappings_diff, version1, version2):
        return {
            'meta': {
                'version1': {
                    'uri': version1.uri,
                    'concepts': len(concepts_diff.resources1_set),
                    'mappings': len(mappings_diff.resources1_set),
                },
                'version2': {
                    'uri': version2.uri,
                    'concepts': len(concepts_diff.resources2_set),
                    'mappings': len(mappings_diff.resources2_set),
                }
            },
            'concepts': concepts_diff.result,
            'mappings': mappings_diff.result
        }

    @classmethod
    def changelog(cls, version1, version2, verbosity=0):
        """
        version1 is the older version
        version2 is the newer version

        verbosity >= 4 enables full enrichment: concept_class, datatype, names[]
        (with external_id), descriptions[], and prev_* fields for changed concepts
        and mappings.
        """
        # Internal diff runs at verbosity=2: enough to get id lists for changed/new/removed
        # categories (which ChecksumChangelog.process() needs) without also materializing
        # id lists for the same_* categories (which nothing here reads -- same-concept
        # membership is checked against same_standard/same_smart directly, not the result).
        concepts_diff = cls.get_diff(version1, version2, 'concepts', DIFF_RESOURCE_IDS_VERBOSITY)
        mappings_diff = cls.get_diff(version1, version2, 'mappings', DIFF_RESOURCE_IDS_VERBOSITY)
        log = ChecksumChangelog(concepts_diff, mappings_diff, verbosity=verbosity)
        log.process()
        result = VersionCompareMixin.get_changelog_result(concepts_diff, mappings_diff, version1,
                                                          version2, log, verbosity)
        return result

    @staticmethod
    def get_changelog_result(  # pylint: disable=too-many-arguments
            concepts_diff, mappings_diff, version1, version2, log, verbosity):
        result = {
            'meta': {
                'version1': {
                    'uri': version1.uri,
                    'concepts': len(concepts_diff.resources1_set),
                    'mappings': len(mappings_diff.resources1_set),
                },
                'version2': {
                    'uri': version2.uri,
                    'concepts': len(concepts_diff.resources2_set),
                    'mappings': len(mappings_diff.resources2_set),
                }
            },
            **log.result
        }
        if log.enrichment_skipped:
            result['meta']['enrichment_skipped'] = True
        if verbosity > 0:
            concepts_diff.set_concise_result()
            mappings_diff.set_concise_result()
            result['meta']['diff'] = {
                'concepts': concepts_diff.result_concise,
                'mappings': mappings_diff.result_concise,
            }
        return result

    @classmethod
    def save_changelog_and_comparison(cls, uri1, uri2):
        # A version deleted since this was asked for leaves nothing to compare
        version1, version2 = cls._get_versions(uri1, uri2, raise_if_missing=False)
        if not version1:
            logger.info('Skipping changelog: %s or %s no longer exists', uri1, uri2)
            return None
        changelog = cls.find_or_build_changelog(version1, version2)
        start_time = time.time()

        concepts_diff = cls.get_diff(version1, version2, 'concepts', DIFF_RESOURCE_IDS_VERBOSITY)
        mappings_diff = cls.get_diff(version1, version2, 'mappings', DIFF_RESOURCE_IDS_VERBOSITY)

        log = ChecksumChangelog(concepts_diff, mappings_diff, verbosity=CHANGELOG_ENRICHMENT_VERBOSITY)
        log.process()
        changelog.changelog = VersionCompareMixin.get_changelog_result(
            concepts_diff, mappings_diff, version1, version2, log, DIFF_RESOURCE_IDS_VERBOSITY)
        changelog.comparison = VersionCompareMixin.get_compare_result(
            concepts_diff, mappings_diff, version1, version2)
        changelog.extras = changelog.extras or {}
        changelog.extras['elapsed_seconds'] = time.time() - start_time
        if cls._discard_if_deleted(version1, version2):
            return None
        changelog.save()
        return changelog

    @classmethod
    def run_diff(  # pylint: disable=too-many-arguments
            cls, uri1, uri2, is_changelog, verbosity, format_type=JSON_FORMAT, summary=None):
        """`summary`: for a JSON changelog, how many rows of each section to keep (see summarize_changelog)"""
        result = cls._run_diff(uri1, uri2, is_changelog, verbosity, format_type)
        if summary and is_changelog and format_type != cls.MD_FORMAT:
            return summarize_changelog(result, summary)
        return result

    @classmethod
    def _run_diff(cls, uri1, uri2, is_changelog, verbosity, format_type):  # pylint: disable=too-many-arguments
        version1, version2 = cls._get_versions(uri1, uri2)

        if not cls.PERSIST_CHANGELOG:
            if is_changelog:
                result = cls.changelog(version1, version2, verbosity)
                if format_type == cls.MD_FORMAT:
                    from core.sources.changelog_markdown import ChangelogMarkdownGenerator
                    result = {format_type: ChangelogMarkdownGenerator(result).generate()}
                return result
            return cls.compare(version1, version2, verbosity)

        changelog = cls.find_or_build_changelog(version1, version2)
        # HEAD is a moving target -- a previously saved changelog/comparison against HEAD is only
        # trustworthy if nothing has changed in HEAD since it was saved. last_child_update (not
        # updated_at) is used because it only moves when concepts/mappings actually change.
        is_stale = bool(
            changelog.pk and version2.is_head and version2.last_child_update and changelog.updated_at
            and version2.last_child_update > changelog.updated_at
        )

        computed_new_result = False
        if is_changelog:
            saved = None if is_stale else get(changelog, 'changelog')
            if not saved:
                saved = cls.changelog(version1, version2, CHANGELOG_ENRICHMENT_VERBOSITY)
                changelog.changelog = saved
                computed_new_result = True
            result = saved
            if format_type == cls.MD_FORMAT:
                result = {format_type: changelog.changelog_md}
        else:
            saved = None if is_stale else get(changelog, 'comparison')
            if not saved:
                saved = cls.compare(version1, version2, DIFF_RESOURCE_IDS_VERBOSITY)
                changelog.comparison = saved
                computed_new_result = True
            result = saved
        if computed_new_result and not cls._discard_if_deleted(version1, version2):
            changelog.save()

        return result

    @staticmethod
    def delete_version_changelogs(urls):
        from core.repos.models import VersionChangelog
        VersionChangelog.objects.filter(Q(version1_url__in=urls) | Q(version2_url__in=urls)).delete()

    @staticmethod
    def delete_version_checksum_maps(urls):
        from core.repos.models import VersionChecksumMap
        VersionChecksumMap.objects.filter(version_url__in=urls).delete()

    @classmethod
    def _discard_if_deleted(cls, version1, version2):
        # A delete while diffing has already removed this pair's changelogs and maps; drop the maps built since
        deleted = cls._get_deleted_versions(version1, version2)
        if deleted:
            cls.delete_version_checksum_maps([version.url for version in deleted])
            logger.info('Skipping changelog: %s or %s was deleted while comparing', version1.uri, version2.uri)
        return bool(deleted)

    @classmethod
    def _get_deleted_versions(cls, *versions):
        existing = set(cls.objects.filter(id__in=[version.id for version in versions]).values_list('id', flat=True))
        return [version for version in versions if version.id not in existing]

    @classmethod
    def _get_versions(cls, uri1, uri2, raise_if_missing=True):
        version1 = cls.objects.filter(uri=uri1).first()
        version2 = cls.objects.filter(uri=uri2).first()

        missing = [uri for uri, version in ((uri1, version1), (uri2, version2)) if not version]
        if missing:
            if raise_if_missing:
                raise ValueError(f"Version not found: {missing[0]}")
            return None, None

        is_first_head = cls.COMPARES_HEAD_AS_NEWEST and version1.is_head and not version2.is_head
        if is_first_head or (
                version1.created_at and version2.created_at and version1.created_at > version2.created_at):
            version1, version2 = version2, version1

        return version1, version2

    @staticmethod
    def _generate_cache_key(*args, **kwargs):
        key_parts = [repr(arg) for arg in args]
        key_parts += [f"{k}={repr(v)}" for k, v in sorted(kwargs.items())]
        return "|".join(key_parts)

    @classmethod
    def build_checksum_map(cls, url, limit=5, build_changelog=False):  # pragma: no cover
        limit = limit or 5
        source = cls.objects.get(uri=url, version='HEAD')
        versions = list(source.versions.exclude(version='HEAD').order_by('-created_at')[:limit])
        total = len(versions)
        print(f'{url}: building checksum maps for {total} version(s)')
        for index, version in enumerate(versions, start=1):
            print(f'[{index}/{total}] {version.version}: building concepts map')
            cls.get_checksum_map(version, 'concepts')
            print(f'[{index}/{total}] {version.version}: building mappings map')
            cls.get_checksum_map(version, 'mappings')
            print(f'[{index}/{total}] {version.version}: done')
        if build_changelog:
            # oldest -> newest, so each pair's changelog reuses the checksum maps just built above
            ordered = list(reversed(versions))
            pairs = list(zip(ordered, ordered[1:]))
            total_pairs = len(pairs)
            print(f'{url}: building changelog for {total_pairs} consecutive version pair(s)')
            for index, (version1, version2) in enumerate(pairs, start=1):
                print(f'[{index}/{total_pairs}] {version1.version} -> {version2.version}: building changelog')
                cls.save_changelog_and_comparison(version1.uri, version2.uri)
                print(f'[{index}/{total_pairs}] {version1.version} -> {version2.version}: done')
