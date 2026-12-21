"""Expansion health: the class of each member, and the expansion's state, reasons and counts.

A member is judged against the repo version each of its references resolved to, from what the
expansion already recorded. Nothing is resolved anew and no member changes. A member of an expansion
that keeps two versions of one source apart is judged by the references that resolved to a version
it's a member in (get_selecting_references).
"""
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.functional import cached_property

from core.collections.constants import REFERENCE_VALUESET_NOT_EXPANDED, UNRESOLVED_FILTER_TYPE, \
    VERSION_CHECK_FAILED_TYPE, REFERENCE_VALUESET_LOOP, UNRESOLVED_RESOURCE_VERSION_TYPE
from core.common.constants import HEAD
from core.common.utils import drop_version, is_canonical_uri, to_parent_uri

RULES_VERSION = 9
# the first rules that count a repository not found apart from unresolved references
REPOSITORY_NOT_FOUND_RULES_VERSION = 9

# member classes
RELEASE = 'release'
HEAD_MEMBER = 'head'
UNRELEASED = 'unreleased'
INTERIM = 'interim'
MISMATCH = 'mismatch'
AMBIGUOUS = 'ambiguous'
UNATTRIBUTED = 'unattributed'
MEMBER_CLASSES = (RELEASE, UNRELEASED, HEAD_MEMBER, INTERIM, MISMATCH, AMBIGUOUS, UNATTRIBUTED)

# expansion states, in the order they are checked
EMPTY = 'empty'
UNHEALTHY = 'unhealthy'
HEAD_RESOLVED = 'head_resolved'
HEALTHY = 'healthy'

SYSTEM_VERSION_PARAMETER_TYPE = 'expansion.parameters.system-version'
UNRESOLVED_SYSTEM_TYPE = 'reference.system'
VALUE_SET_WITHOUT_EXPANSION = 'value_set_without_expansion'
UNRESOLVED_REFERENCES = 'unresolved_references'
REPOSITORY_NOT_FOUND = 'repository_not_found'
# the reasons get_reasons adds before unresolved_references, in its order
REASONS_BEFORE_UNRESOLVED = (
    'inconsistent_resolution', 'duplicate_repo_versions', 'locked_version_deleted', 'resource_versioned_references')
REASONS_BEFORE_REPOSITORY_NOT_FOUND = (*REASONS_BEFORE_UNRESOLVED, UNRESOLVED_REFERENCES)
# reasons listed as information: they don't make an expansion unhealthy
INFORMATION_REASONS = ('resource_versioned_references',)
RESOURCE_TYPES = ('concepts', 'mappings')
MEMBER_REASONS = (
    # references can't resolve to an unreleased version yet, so its owner needs to see it
    (UNRELEASED, 'unreleased_versions'),
    (INTERIM, 'interim_resource_versions'),
    (MISMATCH, 'version_mismatches'),
    (AMBIGUOUS, 'ambiguous_members'),
    (UNATTRIBUTED, 'unattributed_members'),
)


class ExpansionHealth:
    """Classifies one expansion's members in a few set-based queries per resource type"""
    RELEASED_OR_HEAD_BATCH_SIZE = 10000

    def __init__(self, expansion):
        self.expansion = expansion
        self.collection_version = expansion.collection_version
        # {include reference id: keys of the resolved repo versions its classified members came from}
        self.versions_used_by_reference = {}
        # repositories of the members a resource-versioned reference names that only HEAD, and no release, holds, and of
        # those an import evaluated again took from HEAD
        self.pinned_head_repositories = set()
        # {include reference id: the repo versions it resolved to}, filled for the references a classification needs
        self._resolved = {}
        self._pinned_versions = {}
        self._repo_versions = {}
        self._system_version_cache, self._valueset_version_cache = {}, {}
        # {concept id: ids of the source versions it's a member in}, for the members classify judges last
        self.member_versions = {}
        # {id: source version} of those, and {member id: its version}
        self.membership_versions, self.row_versions = {}, {}
        self._evaluated_again = {}  # {value set version id: is_evaluated_again}

    @cached_property
    def references(self):
        from core.collections.models import Expansion
        references = list(self.collection_version.references.all())
        namespace = Expansion.get_system_version_namespace(self.collection_version.parent_url)
        for reference in references:
            if not reference.namespace:
                # one toggle read for all of them; each reference would otherwise read it on its own
                reference.__dict__['resolution_namespace'] = namespace
        return references

    @cached_property
    def include_references(self):
        return {reference.id: reference for reference in self.references if reference.include}

    def resolve(self, reference_ids):
        """{include reference id: the repo versions it resolved to} for these; resource-versioned ones are judged
        against their repository instead. Each is resolved once, so a page resolves only the references it needs"""
        for reference_id in reference_ids:
            reference = self.include_references.get(reference_id)
            if reference_id in self._resolved or not reference or reference.is_resource_versioned:
                continue
            versions = reference.get_evaluated_repo_versions(
                self.expansion, self._system_version_cache, self._valueset_version_cache)
            self._resolved[reference_id] = list({self.version_key(version): version for version in versions}.values())
        return {
            reference_id: self._resolved[reference_id]
            for reference_id in reference_ids if reference_id in self._resolved}

    @cached_property
    def resolved_versions(self):
        """{include reference id: the repo versions it resolved to}, for all of them"""
        return self.resolve(list(self.include_references))

    def get_pinned_versions(self, reference_id):
        """The active versions of a resource-versioned reference's repository its collection's owner can view, as its
        builds do. Its members are judged by which of them hold them, as any member is. One query per repository,
        whichever version a reference names"""
        from core.sources.models import Source
        if reference_id not in self._pinned_versions:
            reference = self.include_references[reference_id]
            key = (reference.system, reference.resolution_namespace)
            if key not in self._repo_versions:
                repo_version, _ = Source.resolve_reference_expression(*key) if reference.system else (None, None)
                self._repo_versions[key] = list(repo_version.active_versions.filter(
                    self.viewable_versions)) if repo_version and repo_version.id else []
            self._pinned_versions[reference_id] = self._repo_versions[key]
        return self._pinned_versions[reference_id]

    @cached_property
    def viewable_versions(self):
        """A filter of the source versions the collection's owner can view"""
        from core.sources.models import Source
        return self.collection_version.get_owner_viewable_versions_criteria(Source)

    @staticmethod
    def version_key(version):
        from core.sources.models import Source
        return 'source' if isinstance(version, Source) else 'collection', version.id

    @staticmethod
    def get_resource_models(resource_type):
        from core.collections.models import ReferencedConcept, ReferencedMapping
        from core.concepts.models import Concept
        from core.mappings.models import Mapping
        if resource_type == 'concepts':
            return 'concept', Concept, ReferencedConcept
        return 'mapping', Mapping, ReferencedMapping

    def get_member_rows(self, resource_type, member_ids=None):
        members = getattr(self.expansion, resource_type).all()
        if member_ids is not None:
            members = members.filter(id__in=member_ids)
        return members

    def get_attributions(self, resource_type, members):
        """{versioned object id: ids of the include references whose resolved resources hold it}"""
        resource, _, through = self.get_resource_models(resource_type)
        rows = through.objects.filter(
            reference_id__in=list(self.include_references),
            **{f'{resource}__versioned_object_id__in': members.values('versioned_object_id')}
        ).values_list(f'{resource}__versioned_object_id', 'reference_id').distinct()
        attributions = {}
        for versioned_object_id, reference_id in rows:
            attributions.setdefault(versioned_object_id, set()).add(reference_id)
        return attributions

    def get_candidate_versions(self, reference_ids):
        """{key: version} of the repo versions these references resolved to, or whose repository they're pinned in"""
        versions = {
            self.version_key(version): version for versions in self.resolve(reference_ids).values()
            for version in versions}
        for reference_id in reference_ids:
            reference = self.include_references.get(reference_id)
            if reference and reference.is_resource_versioned:
                versions.update({
                    self.version_key(version): version for version in self.get_pinned_versions(reference_id)})
        return versions

    def get_containments(self, resource_type, members, reference_ids, pinned_member_ids):
        """{member id: keys of the repo versions these references resolved to, or are pinned in, that hold it}. A pinned
        repository's other versions are read only for the members a pinned reference judges: an unchanged concept or
        mapping version sits in every version of its source"""
        versions = self.get_candidate_versions(reference_ids)
        resolved_ids = {
            version.id for resolved in self.resolve(reference_ids).values() for version in resolved
            if self.version_key(version)[0] == 'source'}
        pinned_ids = {version_id for kind, version_id in versions if kind == 'source'} - resolved_ids \
            if pinned_member_ids else set()
        containments = {}
        self.add_source_containments(resource_type, resolved_ids, members.values('id'), containments)
        for start in range(0, len(pinned_member_ids), self.RELEASED_OR_HEAD_BATCH_SIZE):
            self.add_source_containments(
                resource_type, pinned_ids, pinned_member_ids[start:start + self.RELEASED_OR_HEAD_BATCH_SIZE],
                containments)
        self.add_value_set_containments(resource_type, members, versions, containments)
        return containments

    def add_source_containments(self, resource_type, source_ids, member_ids, containments):
        resource, klass = self.get_resource_models(resource_type)[:2]
        if source_ids:
            for member_id, source_id in klass.sources.through.objects.filter(
                    source_id__in=list(source_ids), **{f'{resource}_id__in': member_ids}
            ).values_list(f'{resource}_id', 'source_id'):
                containments.setdefault(member_id, set()).add(('source', source_id))

    def get_pinned_member_ids(self, member_rows, attributions):
        """Members some resource-versioned reference judges"""
        pinned = {reference.id for reference in self.include_references.values() if reference.is_resource_versioned}
        return [
            member_id for member_id, versioned_object_id in member_rows
            if pinned & attributions.get(versioned_object_id, set())]

    @staticmethod
    def add_value_set_containments(resource_type, members, versions, containments):
        """A value set's members are judged against that collection version's default expansion"""
        from core.collections.models import Expansion
        resource = resource_type[:-1]
        expansion_uris = {
            version.expansion_uri: version_id for (kind, version_id), version in versions.items()
            if kind == 'collection' and version.expansion_uri
        }
        if expansion_uris:
            collection_version_ids = dict(
                (expansion_id, expansion_uris[uri]) for expansion_id, uri in
                Expansion.objects.filter(uri__in=list(expansion_uris)).values_list('id', 'uri'))
            rows = getattr(Expansion, resource_type).through.objects.filter(
                expansion_id__in=list(collection_version_ids), **{f'{resource}_id__in': members.values('id')}
            ).values_list(f'{resource}_id', 'expansion_id')
            for member_id, expansion_id in rows:
                containments.setdefault(member_id, set()).add(('collection', collection_version_ids[expansion_id]))

    def get_unheld_member_ids(self, member_rows, attributions, containments):
        """Members that some reference judges by whether a release or HEAD holds them: none of its versions does"""
        unheld = []
        for member_id, versioned_object_id in member_rows:
            if member_id == versioned_object_id:
                continue
            held_keys = containments.get(member_id, set())
            if any(
                    not self.include_references[reference_id].is_resource_versioned and
                    not {self.version_key(version) for version in self._resolved.get(reference_id, [])} & held_keys
                    for reference_id in attributions.get(versioned_object_id, set())):
                unheld.append(member_id)
        return unheld

    def get_visible_source_filter(self):
        """Sources the collection's owner can view, as its builds do. Health names no version, so a reader learns no
        release's name from it"""
        from core.sources.models import Source
        return Exists(Source.objects.filter(self.viewable_versions, id=OuterRef('source_id')))

    def get_released_or_head_member_ids(self, resource_type, member_ids):
        """Those of member_ids that some visible active release, or HEAD, of their source holds. Looked up by id in
        batches: with a subquery of every member the planner scans the whole membership table"""
        resource, klass, _ = self.get_resource_models(resource_type)
        held = set()
        for start in range(0, len(member_ids), self.RELEASED_OR_HEAD_BATCH_SIZE):
            held.update(klass.sources.through.objects.filter(
                (Q(source__released=True, source__is_active=True) | Q(source__version=HEAD)) &
                self.get_visible_source_filter(),
                **{f'{resource}_id__in': member_ids[start:start + self.RELEASED_OR_HEAD_BATCH_SIZE]}
            ).values_list(f'{resource}_id', flat=True).distinct())
        return held

    def is_unexpanded(self, versions):
        return bool(versions) and all(
            self.version_key(version)[0] == 'collection' and not version.expansion_uri for version in versions)

    @cached_property
    def unexpanded_value_set_reference_ids(self):
        """Include references whose every resolved version is a collection version with no default expansion:
        there is nothing to judge their members against"""
        return {
            reference_id for reference_id, versions in self.resolved_versions.items() if self.is_unexpanded(versions)}

    @cached_property
    def unexpanded_value_set_excludes(self):
        """{id of an exclude reference against value sets with no default expansion: those versions}: they exclude
        nothing"""
        excludes = {}
        for reference in self.references:
            if not reference.include and not reference.system and reference.valueset:
                versions = reference.get_evaluated_repo_versions(
                    self.expansion, valueset_version_cache=self._valueset_version_cache)
                if self.is_unexpanded(versions):
                    excludes[reference.id] = versions
        return excludes

    @cached_property
    def unexpanded_value_set_exclude_ids(self):
        return set(self.unexpanded_value_set_excludes)

    @cached_property
    def unexpanded_value_set_entries(self):
        """{id of a reference naming a value set the build recorded as having no default expansion: the
        (url, namespace) of each such entry it matched}"""
        named = {
            (entry.get('url'), entry.get('namespace') or None)
            for entry in self.expansion.unresolved_repo_versions or []
            if entry.get('reason') == REFERENCE_VALUESET_NOT_EXPANDED}
        urls = {url for url, _ in named}
        matched = {}
        for reference in self.references:
            if not set(reference.valueset or []) & urls:
                continue
            # a canonical URL can resolve differently in another namespace
            keys = {(valueset, reference.resolution_namespace or None) for valueset in reference.valueset} & named
            if keys:
                matched[reference.id] = keys
        return matched

    @cached_property
    def counted_unexpanded_entries(self):
        return set().union(*self.unexpanded_value_set_entries.values())

    def is_counted_as_without_expansion(self, entry):
        return entry.get('reason') == REFERENCE_VALUESET_NOT_EXPANDED and (
            entry.get('url'), entry.get('namespace') or None) in self.counted_unexpanded_entries

    def get_value_set_without_expansion(self):
        value_sets = self.get_unexpanded_value_sets()
        return {'count': count_value_set_references(value_sets), 'value_sets': value_sets}

    def get_unexpanded_value_sets(self):
        """The value sets with no default expansion the references counted name, each with those references. Stored
        once for every reader, so each is shown only the value sets they can view"""
        value_sets = {}

        def add(url, namespace, versions, reference_id):
            key = self.value_set_key(url, namespace, versions)
            value_set = value_sets.setdefault(key, {
                'url': versions[0].versioned_object_url if versions else url,
                'namespace': None if versions else namespace,
                'version_urls': sorted(version.uri for version in versions), 'reference_ids': set(), 'entries': 0})
            value_set['reference_ids'].add(reference_id)

        entry_versions = self.get_entry_versions()
        # a reference's entry is counted once, on the versions grouped under it, as its reason is shown
        grouped = {}
        for reference_id, keys in self.unexpanded_value_set_entries.items():
            for key in keys:
                add(*key, entry_versions[key], reference_id)
                grouped.setdefault(reference_id, set()).update(version.uri for version in entry_versions[key])
        for reference_id, versions in [
                *((_id, self.resolved_versions[_id]) for _id in self.unexpanded_value_set_reference_ids),
                *self.unexpanded_value_set_excludes.items()]:
            for version in versions:
                if version.uri not in grouped.get(reference_id, set()):
                    add(None, None, [version], reference_id)
        self.add_unresolved_entries(value_sets, entry_versions)
        return sorted((
            {**value_set, 'reference_ids': sorted(value_set['reference_ids'])} for value_set in value_sets.values()
        ), key=lambda value_set: (value_set['url'] or '', value_set['version_urls']))

    def get_entry_versions(self):
        """{(url, namespace) of each counted entry: the value set versions it names}"""
        keys = self.counted_unexpanded_entries
        recorded = self.expansion.get_recorded_collection_versions() if keys else []
        return {key: self.expansion.get_valueset_entry_versions(*key, recorded) for key in keys}

    @staticmethod
    def value_set_key(url, namespace, versions):
        # an entry names every version the build recorded for it: a reader is shown it only if they can view all
        return tuple(sorted(version.uri for version in versions)) or (url, namespace)

    def add_unresolved_entries(self, value_sets, entry_versions):
        """How many unresolved entries each value set stands for: one a reader can't view counts them as unresolved"""
        for entry in self.expansion.unresolved_repo_versions or []:
            if self.is_counted_as_without_expansion(entry):
                url, namespace = entry.get('url'), entry.get('namespace') or None
                value_sets[self.value_set_key(url, namespace, entry_versions[(url, namespace)])]['entries'] += 1

    def judge(self, member, reference_id, containments, released_or_head_ids):  # pylint: disable=too-many-arguments
        """The class one reference gives a member (None: nothing to judge it against), and the keys of its
        resolved repo versions that hold it"""
        member_id, versioned_object_id = member
        reference = self.include_references[reference_id]
        is_pinned = reference.is_resource_versioned
        candidates = self.get_pinned_versions(reference_id) if is_pinned else self._resolved.get(reference_id, [])
        if not is_pinned and self.is_unexpanded(candidates):
            return None, set()
        holders = [
            version for version in candidates if self.version_key(version) in containments.get(member_id, set())]
        # none once a removal without FHIR's rules clears versions_apart (Expansion.forget_memberships): an import then
        # reads as for any expansion, and so does a concept version a reference names, until a build under the rules
        recorded_in = self.member_versions.get(member_id)
        if not holders and recorded_in and not is_pinned and candidates and all(
                self.is_evaluated_again(version, reference_id) for version in candidates):
            # its own expansion needn't hold what that gave: judged by the source versions its memberships record
            holders = [self.membership_versions[_id] for _id in recorded_in & self.membership_versions.keys()]
            self.pinned_head_repositories.update(
                drop_version(version.uri) for version in holders if version.version == HEAD)
        holder_keys = {self.version_key(version) for version in holders}
        # a resolved one is in HEAD if all its holders are HEAD; a pinned one if HEAD is among them
        in_head = bool(holders) and (any if is_pinned else all)(version.version == HEAD for version in holders)
        if member_id == versioned_object_id:
            # a HEAD concept or mapping uses HEAD when OCL's build made it: its reference resolved to HEAD, and makes
            # HEAD's own rows there. Any other is a mismatch
            made_by_build = in_head and reference.makes_head_rows
            return (HEAD_MEMBER if made_by_build else MISMATCH), holder_keys
        # a HEAD carrying the legacy released flag isn't a release
        if any(version.released and version.version != HEAD for version in holders):
            return RELEASE, holder_keys
        if holders:
            if is_pinned and in_head:
                self.pinned_head_repositories.update(drop_version(version.uri) for version in holders)
            return HEAD_MEMBER if in_head else UNRELEASED, holder_keys
        # a pinned member's repository versions are all candidates, so none holding it leaves it interim
        return (MISMATCH if not is_pinned and member_id in released_or_head_ids else INTERIM), holder_keys

    @staticmethod
    def get_member_class(resource_type, judgements):
        """The class its references give a member: {(class, whether the reference names versions without it)}. A mapping
        is a member once, in its newest version, so one that names an older release doesn't disagree with one whose
        release holds it"""
        classes = {member_class for member_class, _ in judgements}
        if resource_type == 'mappings' and RELEASE in classes:
            classes = {member_class for member_class, names_others in judgements if not names_others}
        if len(classes) > 1:
            return AMBIGUOUS
        return classes.pop() if classes else UNATTRIBUTED

    def classify(self, resource_type, member_ids=None):
        """{member id: (class, ids of the references that judged it, is a HEAD object)}, all members or those given.
        Only the references the members are attributed to are resolved"""
        members = self.get_member_rows(resource_type, member_ids)
        member_rows = list(members.values_list('id', 'versioned_object_id'))
        if not member_rows:
            return {}
        attributions = self.get_attributions(resource_type, members)
        containments = self.get_containments(
            resource_type, members, sorted(set().union(*attributions.values()) if attributions else set()),
            self.get_pinned_member_ids(member_rows, attributions))
        released_or_head_ids = self.get_released_or_head_member_ids(
            resource_type, self.get_unheld_member_ids(member_rows, attributions, containments))
        self.read_member_versions(resource_type, members, member_ids)
        classes = {}
        for member in member_rows:
            reference_ids = self.get_selecting_references(
                sorted(attributions.get(member[1], set())), self.member_versions.get(member[0]),
                self.row_versions.get(member[0]))
            judgements = set()
            for reference_id in reference_ids:
                member_class, holder_keys = self.judge(member, reference_id, containments, released_or_head_ids)
                if member_class is None:
                    continue
                judgements.add((member_class, not holder_keys and self.names_found_versions(reference_id)))
                self.versions_used_by_reference.setdefault(reference_id, set()).update(holder_keys)
            classes[member[0]] = (
                self.get_member_class(resource_type, judgements), reference_ids, member[0] == member[1])
        return classes

    def read_member_versions(self, resource_type, members, member_ids):
        """What the memberships of these members say: member_versions, the source versions those are, and each
        member's own version"""
        from core.sources.models import Source
        self.member_versions = self.get_member_versions(resource_type, member_ids)
        self.membership_versions = Source.objects.filter(self.viewable_versions).in_bulk(
            set().union(*self.member_versions.values()))
        self.row_versions = dict(members.values_list('id', 'version')) if self.member_versions else {}

    def get_member_versions(self, resource_type, member_ids=None):
        """{concept id: ids of the source versions it's a member in}, for an expansion that keeps two versions of one
        source apart (MemberVersions); {} for any other"""
        from core.collections.models import ConceptMembership
        if resource_type != 'concepts' or not self.expansion.versions_apart:
            return {}
        memberships = ConceptMembership.objects.filter(expansion_id=self.expansion.id)
        if member_ids is not None:
            memberships = memberships.filter(concept_id__in=member_ids)
        versions = {}
        for concept_id, version_id in memberships.values_list('concept_id', 'source_version_id'):
            versions.setdefault(concept_id, set()).add(version_id)
        return versions

    @cached_property
    def imports(self):
        """The value sets its references import, as a build under FHIR's rules reads them (ValueSetImports)"""
        from core.collections.evaluation import ExpansionEvaluation
        from core.collections.models import ValueSetImports
        return ValueSetImports(
            ExpansionEvaluation(fhir_rules=True), self.collection_version, self.expansion.parameters)

    def is_evaluated_again(self, version, reference_id):
        """Whether the build evaluated this value set version again for the reference under FHIR's rules rather than
        read its default expansion as it was: then that expansion needn't hold what the reference took. As the build
        recorded it; for one built before it did, as a build now would (ValueSetImports.is_stable)"""
        if self.version_key(version)[0] != 'collection':
            return False
        if self.expansion.evaluated_again is not None:  # as its build recorded
            return version.id in self.expansion.evaluated_again.get(str(reference_id), [])
        if version.id not in self._evaluated_again:
            stored = self.imports.default_expansion(version)
            self._evaluated_again[version.id] = bool(stored) and not self.imports.is_stable(version, stored)
        return self._evaluated_again[version.id]

    def get_selecting_references(self, reference_ids, version_ids, resource_version):
        """Of the references a member is attributed to, those that resolved to a version it's a member in or that
        name its concept version, when it records its versions and some did: a member a reference took from the older
        version it names is judged by that reference, not by one that resolved to a newer version without it"""
        if not version_ids:
            return reference_ids
        selecting = [
            reference_id for reference_id in reference_ids if any(
                self.version_key(version) == ('source', version_id)
                for version in self._resolved.get(reference_id, []) for version_id in version_ids) or
            self.include_references[reference_id].resource_version == resource_version]
        return selecting or reference_ids

    def get_repository_versions(self):
        """{repository URL: (ids of its recorded versions, ids of those OCL chose, for references that name none)}"""
        repositories = {}
        for relation, is_evaluated in (
                ('explicit_source_versions', False), ('evaluated_source_versions', True),
                ('explicit_collection_versions', False), ('evaluated_collection_versions', True)):
            for version_id, uri in getattr(self.expansion, relation).values_list('id', 'uri'):
                version_ids, chosen_ids = repositories.setdefault(drop_version(uri), (set(), set()))
                version_ids.add(version_id)
                if is_evaluated:
                    chosen_ids.add(version_id)
        return repositories

    @staticmethod
    def names_versions(reference):
        """Whether it names the versions it resolves to. A value-set-only reference that names each value set's version
        does, as the build records it"""
        return not reference.is_versionless_expression or (not reference.system and all(
            reference.is_explicit_valueset(valueset) for valueset in reference.valueset or [] if valueset))

    @staticmethod
    def names_entry_version(entry):
        """Whether a system-version entry names its version, as the resolver reads a reference's system
        (CollectionReference.names_repo_version): url|version, or a relative URL's fifth segment, query dropped, but
        HEAD. One that names none follows the latest release"""
        from core.collections.evaluation import ExpansionEvaluation
        url, named = ExpansionEvaluation.split_version(entry)
        if named or is_canonical_uri(url):
            return bool(named)
        path = to_parent_uri(url.split('?')[0]).strip('/').split('/')
        return len(path) > 4 and path[4] not in ('', HEAD)

    @cached_property
    def versions_given(self):
        """{(repository URL, version)} that the expansion's system-version names for references that name no version: a
        release made with a lock writes its locks there"""
        from core.collections.models import Expansion, ExpansionParameters
        value = str(ExpansionParameters.get_system_version(self.expansion.parameters) or '')
        namespace = Expansion.get_system_version_namespace(self.collection_version.parent_url)
        return {(version.versioned_object_url, version.version)
                for entry, version in Expansion.resolve_system_version_entries(value, namespace)
                if version.id and self.names_entry_version(entry)}

    def names_found_versions(self, reference_id):
        """Whether it names the versions it resolves to, or it has a system and the expansion's system-version names
        them, and they're there: a named version can be deleted"""
        versions = self._resolved.get(reference_id)
        reference = self.include_references[reference_id]
        return bool(versions) and (self.names_versions(reference) or bool(reference.system) and all(
            (drop_version(version.uri), version.version) in self.versions_given for version in versions))

    def get_inconsistent_repositories(self):
        """Repositories whose unversioned references took their members from versions no one version is common to;
        read from the members classified, so it follows classify"""
        used_by_repository = {}
        for reference_id, versions in self.resolved_versions.items():
            if self.names_versions(self.include_references[reference_id]):
                continue
            used = self.versions_used_by_reference.get(reference_id, set())
            keys_by_repository = {}
            for version in versions:
                if self.version_key(version) in used:
                    keys_by_repository.setdefault(drop_version(version.uri), set()).add(self.version_key(version))
            for repository, keys in keys_by_repository.items():
                used_by_repository.setdefault(repository, []).append(keys)
        return sorted(
            repository for repository, used_keys in used_by_repository.items()
            if len(used_keys) > 1 and not set.intersection(*used_keys))

    def get_head_resolved_repositories(self):
        """Those references resolved to at HEAD, or pin a version of that no release holds; read after classify"""
        return sorted(self.pinned_head_repositories | {
            drop_version(version.uri) for versions in self.resolved_versions.values() for version in versions
            if version.version == HEAD
        })

    def get_deleted_locks(self):
        """The URLs of the locked versions that were deleted, each once: those that were public, and the others. Health
        is stored, not computed per viewer, so who reads it decides which it names (name_deleted_versions)"""
        is_public = {entry['url']: entry.get('public') for entry in self.expansion.deleted_locked_repo_versions or []}
        return [url for url in sorted(is_public) if is_public[url]], [
            url for url in sorted(is_public) if not is_public[url]]

    def get_evaluated_resource_version_entries(self, unresolved):
        """The resource-version entries of references whose repository version was found. A build records one for a
        pinned reference whose repository it couldn't find too, which is counted only as a repository not found"""
        missing = {
            (entry.get('url'), entry.get('namespace') or None, entry.get('version'))
            for entry in unresolved if entry.get('type') == UNRESOLVED_SYSTEM_TYPE}
        # one with no namespace of its own was built in its owner's, or in none with the URL registries off then
        owner = self.collection_version.parent_url
        unevaluated = {
            (reference.expression, reference.namespace or None) for reference in self.references
            if any((reference.system, namespace, reference.version) in missing for namespace in (
                [reference.namespace] if reference.namespace else [None, owner]))
        } if missing else set()
        return [
            entry for entry in unresolved if entry.get('type') == UNRESOLVED_RESOURCE_VERSION_TYPE and
            (entry.get('url'), entry.get('namespace') or None) not in unevaluated]

    def get_reasons(self, member_counts, head_counts):
        reasons = []

        def add(code, count, **extra):
            if count:
                reasons.append({'code': code, 'count': count, **extra})

        inconsistent = self.get_inconsistent_repositories()
        add('inconsistent_resolution', len(inconsistent), repositories=inconsistent)
        repositories = self.get_repository_versions()
        # a version that references name on purpose, beside the one OCL chose, is information
        duplicates = sorted(uri for uri, (_, chosen_ids) in repositories.items() if len(chosen_ids) > 1)
        add('duplicate_repo_versions', len(duplicates), repositories=duplicates)
        public, private = self.get_deleted_locks()
        add('locked_version_deleted', len(public + private), versions=public,
            **({'private_versions': private} if private else {}))
        add('resource_versioned_references', len(
            [reference for reference in self.references if reference.is_resource_versioned]))
        unresolved = self.expansion.unresolved_repo_versions or []
        # only a reference OCL evaluated that matched nothing: a concept or mapping version no repository version holds
        add(UNRESOLVED_REFERENCES, len(self.get_evaluated_resource_version_entries(unresolved)))
        # OCL couldn't evaluate these, so they are counted apart from references that resolved to nothing. A value set
        # with no expansion is counted once, as one without expansion; one no reference matches any more is still here
        add(REPOSITORY_NOT_FOUND, len([
            entry for entry in unresolved if entry.get('type') not in (
                SYSTEM_VERSION_PARAMETER_TYPE, UNRESOLVED_FILTER_TYPE, VERSION_CHECK_FAILED_TYPE,
                UNRESOLVED_RESOURCE_VERSION_TYPE) and
            entry.get('reason') != REFERENCE_VALUESET_LOOP and not self.is_counted_as_without_expansion(entry)]))
        add('filter_not_applied', len([entry for entry in unresolved if entry.get('type') == UNRESOLVED_FILTER_TYPE]))
        add(VALUE_SET_WITHOUT_EXPANSION, **self.get_value_set_without_expansion())
        add('system_version_unresolved', len(
            [entry for entry in unresolved if entry.get('type') == SYSTEM_VERSION_PARAMETER_TYPE]))
        # a version check-system-version doesn't name: only under the version rules FHIR's evaluations follow
        add('version_check_failed', len(
            [entry for entry in unresolved if entry.get('type') == VERSION_CHECK_FAILED_TYPE]))
        # a value set that leads back to one it's evaluated within: only under the rules FHIR's evaluations follow
        add('value_set_loop', len([entry for entry in unresolved if entry.get('reason') == REFERENCE_VALUESET_LOOP]))
        for member_class, code in MEMBER_REASONS:
            count = sum(member_counts[resource_type][member_class] for resource_type in RESOURCE_TYPES)
            if member_class in (MISMATCH, AMBIGUOUS):
                # the reasons that can hold HEAD concepts and mappings name them
                add(code, count, head_concept=head_counts['concepts'][member_class],
                    head_mapping=head_counts['mappings'][member_class])
            else:
                add(code, count)
        multiple_named = sorted(
            uri for uri, (version_ids, chosen_ids) in repositories.items()
            if len(version_ids) > 1 and len(chosen_ids) < 2)
        return reasons, multiple_named

    def compute(self):
        """The expansion's health summary; changes nothing"""
        member_counts, head_counts, total = {}, {}, 0
        for resource_type in RESOURCE_TYPES:
            classes = self.classify(resource_type)
            counts = {member_class: 0 for member_class in MEMBER_CLASSES}
            head_counts[resource_type] = {member_class: 0 for member_class in MEMBER_CLASSES}
            for member_class, _, is_head_object in classes.values():
                counts[member_class] += 1
                if is_head_object:
                    head_counts[resource_type][member_class] += 1
            member_counts[resource_type] = counts
            total += len(classes)
        reasons, multiple_named = self.get_reasons(member_counts, head_counts)
        head_resolved = self.get_head_resolved_repositories()
        if not total:
            state = EMPTY
        elif has_problem(reasons):
            state = UNHEALTHY
        elif head_resolved:
            state = HEAD_RESOLVED
        else:
            state = HEALTHY
        return {
            'state': state,
            'reasons': reasons,
            'members': member_counts,
            'head_resolved_repositories': head_resolved,
            'multiple_named_versions': multiple_named,
            'rules_version': RULES_VERSION,
            'computed_at': timezone.now().isoformat(),
        }


def has_problem(reasons):
    return any(reason.get('code') not in INFORMATION_REASONS for reason in reasons)


def count_value_set_references(value_sets):
    return len(set().union(*(value_set['reference_ids'] for value_set in value_sets)))


def get_health_value_set_urls(health):
    """URLs of the value set versions a stored health names, for ValueSetViewAccess to read at once"""
    return [
        url for reason in (health or {}).get('reasons') or []
        if reason.get('code') == VALUE_SET_WITHOUT_EXPANSION for value_set in reason.get('value_sets') or []
        for url in value_set.get('version_urls') or []]


def get_health_repository_urls(health):
    """URLs of the repositories a stored health names: those it resolved at HEAD or at several versions"""
    health = health or {}
    return [
        *(health.get('head_resolved_repositories') or []), *(health.get('multiple_named_versions') or []),
        *(url for reason in health.get('reasons') or [] for url in reason.get('repositories') or [])]


def get_health_urls(health):
    """Every URL whose access decides what a stored health names, for ValueSetViewAccess to read at once"""
    return get_health_value_set_urls(health) + get_health_repository_urls(health) + [
        drop_version(url) for reason in (health or {}).get('reasons') or [] for url in reason.get('versions') or []]


def without_hidden_repositories(health, access):
    """A stored health that names the repositories the reader can view. Its state and counts are the expansion's own"""
    urls = get_health_repository_urls(health)
    access.prime_urls(urls)
    if all(access.can_view_url(url) for url in urls):
        return health

    def keep(named):
        return [url for url in named or [] if access.can_view_url(url)]
    return {
        **health,
        'head_resolved_repositories': keep(health.get('head_resolved_repositories')),
        'multiple_named_versions': keep(health.get('multiple_named_versions')),
        'reasons': [
            {**reason, 'repositories': keep(reason['repositories'])} if 'repositories' in reason else reason
            for reason in health.get('reasons') or []]}


def may_know_deleted_version(url, was_public, access):
    """A deleted version can't be asked who views it any more: one that was public shows to who can view its
    repository, and any to its repository's owner or organization's members"""
    return bool(url) and (access.is_staff or (was_public and access.can_view_url(drop_version(url))) or
                          access.is_insider_of_url(url))


def name_deleted_versions(reason, access, rules_version):
    """The reason that counts deleted versions, with those the reader may know"""
    versions = reason.get('versions') or []
    public = versions if (rules_version or 0) >= 4 else []  # before, they were one list, whatever their access was
    return {
        **{key: value for key, value in reason.items() if key != 'private_versions'},
        'versions': sorted(url for url in versions + (reason.get('private_versions') or []) if may_know_deleted_version(
            url, url in public, access))}


def get_deleted_locks_for(entries, access):
    """An expansion's records of its deleted locked versions (deleted_locked_repo_versions), those the reader may know,
    as its health names them: a URL's last record says whether it was public, as get_deleted_locks reads it"""
    was_public = {entry.get('url'): entry.get('public') for entry in entries or []}
    return [entry for entry in entries or [] if may_know_deleted_version(
        entry.get('url'), was_public[entry.get('url')], access)]


def can_view_value_set(value_set, access):
    """Only if the reader can view every version it names, as the unresolved entry's reason is shown"""
    urls = value_set.get('version_urls') or []
    return bool(urls) and all(access.can_view_url(url) for url in urls)


def get_health_for(health, access):
    """Stored health as one reader may see it: a value set they can't view answers as not found, so it isn't counted
    as one without expansion, and any unresolved entry it left counts as a repository not found. The state follows the
    reasons left. Health stored before it named its value sets counts none, except for staff"""
    if not health:
        return health
    if any(reason.get('code') == 'locked_version_deleted' for reason in health.get('reasons') or []):
        health = {**health, 'reasons': [
            name_deleted_versions(reason, access, health.get('rules_version'))
            if reason.get('code') == 'locked_version_deleted' else reason for reason in health['reasons']]}
    if access.is_staff:
        return health
    return without_hidden_repositories(with_hidden_value_sets_unresolved(health, access), access)


def with_hidden_value_sets_unresolved(health, access):
    reasons = health.get('reasons')
    if not reasons or all(reason.get('code') != VALUE_SET_WITHOUT_EXPANSION for reason in reasons):
        return health
    access.prime_urls(get_health_value_set_urls(health))
    kept, hidden_entries = [], 0
    for reason in reasons:
        if reason.get('code') != VALUE_SET_WITHOUT_EXPANSION:
            kept.append(reason)
            continue
        value_sets = []
        for value_set in reason.get('value_sets') or []:
            if can_view_value_set(value_set, access):
                value_sets.append(value_set)
            else:
                hidden_entries += value_set.get('entries') or 0
        count = count_value_set_references(value_sets)
        if count:
            kept.append({**reason, 'count': count, 'value_sets': value_sets})
    if hidden_entries:
        # health stored under older rules counted a value set not found among unresolved references
        code, before = (REPOSITORY_NOT_FOUND, REASONS_BEFORE_REPOSITORY_NOT_FOUND) if (
            health.get('rules_version') or 0) >= REPOSITORY_NOT_FOUND_RULES_VERSION else (
            UNRESOLVED_REFERENCES, REASONS_BEFORE_UNRESOLVED)
        counted = next((reason for reason in kept if reason.get('code') == code), None)
        if counted:
            kept[kept.index(counted)] = {**counted, 'count': counted['count'] + hidden_entries}
        else:
            # where the computation puts it, so it reads as a value set not found would
            position = next((index for index, reason in enumerate(kept) if reason.get('code') not in before), len(kept))
            kept.insert(position, {'code': code, 'count': hidden_entries})
    state = health.get('state')
    if state == UNHEALTHY and not has_problem(kept):
        state = HEAD_RESOLVED if health.get('head_resolved_repositories') else HEALTHY
    return {**health, 'state': state, 'reasons': kept}


class ValueSetViewAccess:
    """Which value set versions one reader can view, as has_view_access says, each read once: whatever a page asks
    about is read in a few queries, not one per item"""
    CONTEXT_KEY = '_value_set_view_access'

    def __init__(self, user):
        self.user = user
        self._by_url = {}
        self._by_id = {}
        self._head_public = {}
        self._organization_ids = None
        self._owner_urls = None

    @classmethod
    def for_context(cls, context):
        """The one a serializer context, and so its nested and listed serializers, shares"""
        user = getattr((context or {}).get('request'), 'user', None)
        if context is None:
            return cls(user)
        if cls.CONTEXT_KEY not in context:
            context[cls.CONTEXT_KEY] = cls(user)
        return context[cls.CONTEXT_KEY]

    @property
    def is_staff(self):
        return bool(getattr(self.user, 'is_staff', False))

    @property
    def organization_ids(self):
        if self._organization_ids is None:
            self._organization_ids = set(self.user.organizations.values_list('id', flat=True))
        return self._organization_ids

    def prime_urls(self, urls):
        """Reads the active versions at these URLs, of collections and sources; one not found can't be viewed"""
        from core.collections.models import Collection
        from core.sources.models import Source
        missing = {url for url in urls if url and url not in self._by_url}
        if not missing:
            return
        source_urls = {url for url in missing if url.split('/')[3:4] == ['sources']}
        viewable_sources = set(Source.get_viewable(
            Source.objects.filter(uri__in=source_urls, is_active=True), self.user).values_list('uri', flat=True))
        versions = {version.uri: version for version in Collection.objects.filter(
            uri__in=missing - source_urls, is_active=True)}
        self.prime_versions(versions.values())
        for url in missing:
            self._by_url[url] = url in viewable_sources or (url in versions and self.can_view(versions[url]))

    @staticmethod
    def head_key(version):
        return version.organization_id, version.user_id, version.mnemonic

    def prime_versions(self, versions):
        """Reads the HEADs of these versions at once: a version is public only while its HEAD is"""
        from core.collections.models import Collection
        keys = {
            self.head_key(version) for version in versions
            if not self.is_staff and version.public_can_view and version.version != HEAD} - set(self._head_public)
        if not keys:
            return
        owners = Q(organization_id__in={key[0] for key in keys if key[0]}) | Q(
            user_id__in={key[1] for key in keys if key[1]})
        heads = {}
        for *key, public_access in Collection.objects.filter(
                owners, mnemonic__in={key[2] for key in keys}, version=HEAD, is_active=True
        ).values_list('organization_id', 'user_id', 'mnemonic', 'public_access'):
            heads.setdefault(tuple(key), public_access)
        for key in keys:
            # no HEAD leaves a public version public, as is_publicly_viewable does
            self._head_public[key] = key not in heads or Collection.is_public_access(heads[key])

    def is_publicly_viewable(self, version):
        if not version.public_can_view:
            return False
        if version.version == HEAD:
            return True
        key = self.head_key(version)
        if key not in self._head_public:
            self.prime_versions([version])
        return self._head_public[key]

    def can_view(self, version):
        if version.id not in self._by_id:
            self._by_id[version.id] = self.is_staff or self.is_publicly_viewable(version) or self.is_insider(version)
        return self._by_id[version.id]

    def can_view_repo_version(self, version):
        """can_view for a source version too: that one reads collections only, by ids sources share"""
        from core.collections.models import Collection
        return self.is_staff or (
            self.can_view(version) if isinstance(version, Collection) else self.can_view_url(version.uri))

    def is_insider(self, version):
        """Whether they own the version's repository, or belong to the organization that does"""
        if not getattr(self.user, 'is_authenticated', False):
            return False
        return version.organization_id in self.organization_ids if version.organization_id else (
            version.user_id == self.user.id)

    def is_insider_of_url(self, url):
        """The same for the URL of a repository that can be gone"""
        if not getattr(self.user, 'is_authenticated', False):
            return False
        if self._owner_urls is None:
            self._owner_urls = {self.user.uri, *self.user.organizations.values_list('uri', flat=True)}
        return '/'.join([*url.split('/')[:3], '']) in self._owner_urls

    def can_view_url(self, url):
        if not url:
            return False
        if url not in self._by_url:
            self.prime_urls([url])
        return self._by_url[url]
