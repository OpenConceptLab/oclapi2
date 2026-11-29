"""
A value set's compose, resolved for one request: what $validate-code asks one code at a time and $expand walks.

- Each include and exclude is a ConceptSource: a code system (its version by the request's version rules,
  core.fhir.engine.context), then its enumerated concepts (with the value set's own display, designations and
  extensions for each) or its filters, all of which apply; and the value sets it imports, carried, built in, stored, or
  contained (#id, inside the value set that contains them). A code system and imports in one include intersect, as
  FHIR defines; includes add up, two versions of a code system kept apart; excludes take away (a whole version's
  codes whatever version included them, codes or filters in a stated version from that version only). The value
  set's versionsMatch expansion parameter changes both, as the IG's overload cases have it: true merges each code's
  versions into the newest, false keeps every exclude to its own version. An include
  of a wildcard version holds a coding at the coding's own version when the wildcard names it.
- compose.inactive false leaves inactive codes out. The request's own inputs (activeOnly, the text filter, paging,
  nesting) are the operations'.
- Membership is True, False, or None when the answer depends on something unknown: a code system or version the
  request doesn't resolve, a fragment that doesn't have the code, an import that can't be found.
- What the IG makes an error of the definition is raised (vs-invalid, a 4xx): an import of itself, directly or through
  others (a value set imported twice by different routes is not); a filter with no value; a filter or modifier
  extension the code system or server doesn't understand; a regex RE2 can't run. A missing import is reported in
  `issues` and leaves membership open, as $validate-code reports it.
- Walking is bounded by the request's build limit and deadline.
"""
import copy
from collections import namedtuple
from functools import cmp_to_key

from core.fhir.engine import api, messages, versions
from core.fhir.engine.context import StoredRepository, split
from core.fhir.engine.outcome import Issues
from core.fhir.engine.params import value_set_parameters

# system, version, code; provider and concept (the code system's handle: None for a stored import's member);
# vs_concept, the value set's own entry for it when enumerated (or a stored import's expansion entry); source, the
# ConceptSource it came from
Member = namedtuple('Member', 'system version code provider concept vs_concept source')
Membership = namedtuple('Membership', 'result members excluded unknown')
ValueSetInfo = namedtuple('ValueSetInfo', 'url version status experimental standards_status')
HIERARCHY_FILTERS = ('is-a', 'descendent-of', 'generalizes')
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
CHECK_EVERY = 200  # members walked between deadline checks


def unique(values):
    return list(dict.fromkeys(value for value in values if value))


def refused(key, expression=None, **values):
    return messages.issue('error', 'invalid', 'vs-invalid', key, expression=expression, **values)


class ConceptSource:  # pylint: disable=too-many-instance-attributes
    """One include or exclude."""

    def __init__(self, compose, role, index, data):
        self.compose, self.role, self.data = compose, role, data
        self.path = f'ValueSet.compose.{role}[{index}]'
        self.system, self.version_stated = data.get('system'), data.get('version')
        self.concepts, self.filters = data.get('concept') or [], data.get('filter') or []
        self.kind = 'import' if not self.system else 'concept' if self.concepts else \
            'filter' if self.filters else 'system'
        self.hierarchical = self.kind == 'system' or (
            self.kind == 'filter' and any(item.get('op') in HIERARCHY_FILTERS for item in self.filters))
        self.check_definition()
        self.resolution = compose.context.code_system(self.system, self.version_stated) if self.system else None
        self.bind()
        self.alternates = {}
        self.imports = [compose.import_of(reference) for reference in data.get('valueSet') or []]

    def bind(self):
        """Read the filters and enumerated codes against the code system version resolved: a stored one's by OCL's
        own collection references (StoredContent.include_concepts), a carried one's by the engine."""
        provider = self.provider
        self.stored_set = self.stored_concepts() if provider and self.resolution.row is not None else None
        if self.stored_set is not None:
            self.concept_sets = [self.stored_set]
        else:
            self.concept_sets = [self.concept_set(index, item) for index, item in enumerate(self.filters)] \
                if provider and not self.concepts else []
        fold = provider is not None and not provider.is_case_sensitive()
        self.enumerated = {(item['code'].casefold() if fold else item['code']): item for item in self.concepts}

    def can_be(self, version):
        """Whether this include can be at a coding's own version: it is that version; or its wildcard, or (stating
        none, and not forced) the versions known, include it."""
        resolution = self.resolution
        if resolution is None or not version:
            return False
        if version == resolution.version:
            return True
        if resolution.how == 'forced':
            return False
        if self.version_stated:
            return versions.is_wildcard(self.version_stated) and versions.matches(self.version_stated, version)
        return version in resolution.known_versions

    def at_version(self, version):
        """
        This source at a coding's own version when it can be at it (the IG's version-w cases: an include of 1.x.x holds
        a 1.0.0 coding at 1.0.0); itself otherwise.
        """
        if not self.can_be(version) or version == self.resolution.version:
            return self
        if version not in self.alternates:
            alternate = copy.copy(self)
            alternate.resolution = self.compose.context.code_system(self.system, version, rules=False)
            alternate.bind()
            self.alternates[version] = alternate if alternate.provider is not None else self
        return self.alternates[version]

    @property
    def provider(self):
        return self.resolution.provider if self.resolution else None

    @property
    def version(self):
        return self.resolution.version if self.resolution else None

    def check_definition(self):
        for path, element in [(self.path, self.data), *(
                (f'{self.path}.filter[{index}]', item) for index, item in enumerate(self.filters))]:
            for extension in element.get('modifierExtension') or []:
                raise messages.issue('error', 'business-rule', 'vs-invalid', 'VALUESET_MODIFIER_EXTENSION_UNKNOWN',
                                     expression=path, url=extension.get('url'))
        for index, item in enumerate(self.filters):
            if not item.get('value'):
                raise refused('UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE', f'{self.path}.filter[{index}]',
                              system=self.system, property=item.get('property'), op=item.get('op'))

    def stored_concepts(self):
        """What OCL's references select for this include of a stored code system; a filter they can't express is
        refused, never evaluated by the engine's rules."""
        try:
            return self.compose.context.stored.include_concepts(self.resolution.row, self.data, self.provider,
                                                                self.compose.context.build_limit)
        except api.FilterNotSupported as error:
            index = getattr(error, 'index', 0)
            raise messages.issue('error', 'not-supported', 'not-supported', 'filter_not_supported',
                                 expression=f'{self.path}.filter[{index}]', system=self.system, property=error.prop,
                                 op=error.op, value=error.value) from error

    def concept_set(self, index, item):
        values = {'system': self.system, 'property': item.get('property'), 'op': item.get('op'),
                  'value': item.get('value')}
        try:
            return self.provider.filter(item.get('property'), item.get('op'), item.get('value'))
        except api.FilterNotSupported as error:
            raise refused('filter_not_supported', f'{self.path}.filter[{index}]', **values) from error
        except api.FilterError as error:
            raise refused('filter_invalid', f'{self.path}.filter[{index}]', error=str(error), **values) from error

    @property
    def closed(self):
        return all(concept_set.closed for concept_set in self.concept_sets) and \
            all(item.closed for item in self.imports if item is not None)

    def entry_for(self, concept):
        code = self.provider.code(concept)
        return self.enumerated.get(code.casefold() if not self.provider.is_case_sensitive() else code)

    def selects(self, concept):
        """Whether the code system part (enumerated concepts, else every filter) selects a concept: (bool, entry)."""
        if self.compose.inactive_left_out and self.provider.is_inactive(concept):
            return False, None
        if self.stored_set is not None:
            return concept in self.stored_set, self.entry_for(concept) if self.concepts else None
        if self.concepts:
            entry = self.entry_for(concept)
            return entry is not None, entry
        return all(concept in concept_set for concept_set in self.concept_sets), None

    def member(self, concept, entry=None):
        provider = self.provider
        return Member(self.system, self.version, provider.code(concept), provider, concept, entry, self)

    def system_holds(self, system, code, version=None):
        """(the code system part's members with this code, the resolutions that kept the answer open)."""
        if system != self.system:
            return [], []
        source = self.at_version(version)
        provider = source.provider
        if provider is None:
            return [], [source.resolution]
        concept = provider.locate(code)
        if concept is None:  # a fragment can't say a code isn't in it, but an enumeration that doesn't list it can
            listed = not self.concepts or (code.casefold() if not provider.is_case_sensitive() else code) in \
                source.enumerated
            return [], [source.resolution] if provider.content_mode() == 'fragment' and listed else []
        chosen, entry = source.selects(concept)
        return [source.member(concept, entry)] if chosen else [], []

    def holds(self, system, code, version=None):
        """(its members with this code, the resolutions that kept the answer open, whether an import did)."""
        members = None
        if self.system:
            members, unknown = self.system_holds(system, code, version)
            if not members:  # an import that doesn't hold the code settles what a fragment leaves open
                settled = unknown and any(item is not None and item.matches(system, code, version).result is False
                                          for item in self.imports)
                return [], [] if settled else unknown, False
        for imported in self.imports:
            if imported is None:
                return [], [], True
            found = imported.matches(system, code, version)
            if not found.result:
                return [], list(found.unknown), found.result is None
            if members is None:  # an imported member keeps its own include (a stored import's has none)
                members = [item if item.source else item._replace(source=self) for item in found.members]
        return [member for member in members or [] if not self.compose.left_out(member)], [], False

    def removes(self, member):
        """
        Whether this exclude takes a member away, as the IG's overload cases have it: an exclude of a whole version
        removes the codes it holds whatever version included them; one that names codes or filters in a version it
        states removes them from that version only, and with versionsMatch false every exclude keeps to its version.
        """
        scoped = self.compose.versions_match == 'false' or (
            self.version_stated and self.kind in ('concept', 'filter') and self.compose.versions_match != 'true')
        if self.system and scoped and member.version != self.version:
            return False
        return bool(self.holds(member.system, member.code, member.version)[0])

    def candidates(self):
        provider = self.provider
        if self.concepts:
            for entry in self.concepts:
                concept = provider.locate(entry.get('code'))
                if concept is not None and (self.stored_set is None or concept in self.stored_set):
                    yield concept, entry
        elif self.concept_sets:
            first, *others = self.concept_sets
            for concept in first:
                if all(concept in other for other in others):
                    yield concept, None
        else:
            for concept in provider.iterate_all():
                yield concept, None

    def members(self):
        """Its members, for walking."""
        if self.system:
            if self.provider is None:
                return
            for concept, entry in self.candidates():
                if self.compose.inactive_left_out and self.provider.is_inactive(concept):
                    continue
                code = self.provider.code(concept)
                if all(item is not None and item.matches(self.system, code, self.version).result
                       for item in self.imports):
                    yield self.member(concept, entry)
            return
        if not self.imports or self.imports[0] is None:
            return
        first, *others = self.imports
        for found in first.walk():
            if not self.compose.left_out(found) and all(
                    item is not None and item.matches(found.system, found.code, found.version).result
                    for item in others):
                yield found if found.source else found._replace(source=self)


class StoredImport:  # pylint: disable=too-many-instance-attributes
    """
    A value set OCL stores, through its api.ValueSetProvider (its stored expansion): imported by a carried one, or
    checked against itself (membership_of). It answers what a ValueSetCompose answers.
    """
    closed, inactive_left_out, versions_match = True, False, None

    def __init__(self, context, provider):
        self.context, self.provider = context, provider
        self.url, self.version = provider.url(), provider.version()
        self.includes, self.excludes, self.unknown, self.missing_imports = [], [], [], []
        self.used_code_systems, self.used_value_sets, self.issues = [], [], Issues()
        self.resource, self.data, self.imported = None, {}, []  # no definition carried: nothing more to read
        status = provider.status() or {}
        self.value_sets = [ValueSetInfo(provider.url(), provider.version(), status.get('status'),
                                        status.get('experimental'), status.get('standards_status'))]
        self.canonical = f'{provider.url()}|{provider.version()}' if provider.version() else provider.url()

    def matches(self, system, code, version=None):
        found = [Member(system, provider.version() if callable(getattr(provider, 'version', None)) else version, code,
                        provider, concept, None, None)
                 for provider, concept in self.provider.members(system, code, version)]
        return Membership(bool(found), found, False, [])

    def walk(self):
        expansion = self.provider.expansion(self.context.params, self.context.build_limit).get('expansion') or {}
        for entry in expansion.get('contains') or []:
            yield Member(entry.get('system'), entry.get('version'), entry.get('code'), None, None, entry, None)

    def systems_for_code(self, code):
        return list(self.provider.systems_for_code(code))

    @property
    def version_rules_used(self):
        return list(self.context.rules_used)


def membership_of(context, target):
    """
    What codes are checked against: a carried (or built-in) value set's compose, or one OCL stores through its
    stored expansion (OCL's own); None for a stored one with no provider. A CodeableConcept of several codings on a
    stored value set is answered this way rather than handed back to the stored path, which refuses it.
    """
    if isinstance(target, StoredRepository):
        provider = context.value_set_provider(target)
        return StoredImport(context, provider) if provider else None
    return ValueSetCompose(context, target)


class ValueSetCompose:  # pylint: disable=too-many-instance-attributes
    """A value set (a TxResource) with its compose resolved for the request (`context`)."""

    def __init__(self, context, value_set, chain=()):
        self.context, self.resource, self.data = context, value_set, value_set.data
        self.url, self.version = value_set.url, value_set.version
        self.key = self.key_of(value_set)
        self.chain = (*chain, self.key)
        self.own_issues = Issues()
        self.own_missing = []  # (url, version, whether default-valueset-version named it), for $expand's message
        compose = self.data.get('compose') if isinstance(self.data.get('compose'), dict) else {}
        self.inactive_left_out = compose.get('inactive') is False
        self.versions_match = next((str(value).lower() for name, value in value_set_parameters(value_set)
                                    if name == 'versionsMatch'), None)
        self.imported = []
        self.includes = [ConceptSource(self, 'include', index, item)
                         for index, item in enumerate(compose.get('include') or [])]
        self.excludes = [ConceptSource(self, 'exclude', index, item)
                         for index, item in enumerate(compose.get('exclude') or [])]

    @staticmethod
    def key_of(resource):
        """What identifies a value set in a chain of imports."""
        if resource.container is not None:
            return f'{ValueSetCompose.key_of(resource.container)}#{resource.id}'
        return resource.canonical or f'#{id(resource.data)}'

    # --- imports ---
    def import_of(self, reference):
        """The value set an include or exclude imports (a ValueSetCompose or StoredImport), or None, reported. One
        reached by several routes is prepared once for the request."""
        self.context.check_time()
        pinned = None
        if isinstance(reference, str) and reference.startswith('#'):
            target = self.resource.contained(reference)
        else:
            url, version = split(reference, None)
            if not version:
                version = pinned = self.context.params.default_value_set_versions.get(url)
            target = self.context.value_set(url, version)
            if isinstance(target, StoredRepository):
                provider = self.context.value_set_provider(target)
                target = StoredImport(self.context, provider) if provider else None
        if target is None:
            named = f'{url}|{pinned}' if pinned else reference
            self.own_issues.add(messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_',
                                               value_set=named))
            self.own_missing.append(split(named, None) + (bool(pinned),))
            return None
        if pinned:
            entry = ('default-valueset-version', f'{url}|{pinned}')
            if entry not in self.context.rules_used:
                self.context.rules_used.append(entry)
        if not isinstance(target, StoredImport):
            key = self.key_of(target)
            if key in self.chain:
                raise messages.issue('error', 'processing', 'vs-invalid', 'VALUESET_CIRCULAR_REFERENCE',
                                     value_set=reference)
            if key not in self.context.composes:
                self.context.composes[key] = ValueSetCompose(self.context, target, self.chain)
            target = self.context.composes[key]
        self.imported.append(target)
        return target

    # --- what it holds ---
    def matches(self, system, code, version=None):
        """
        Membership of one code (a Membership). With a coding's own version, the includes of its code system that can
        be at that version are read at it, and only they count (the IG's overload cases: a 1.0.0 coding of a code only
        2.0.0 has isn't a member); when none can, every include counts.
        """
        members, unknown, still_open = [], [], False
        includes = self.includes
        if version and any(source.system == system and source.can_be(version) for source in includes):
            includes = [source for source in includes
                        if source.system != system or source.can_be(version)]
        for source in includes:
            found, kept_open, imported_open = source.holds(system, code, version)
            members += found
            unknown += kept_open
            still_open = still_open or imported_open
        if not members:
            return Membership(None if unknown or still_open else False, [], False, unknown)
        remaining = self.merged([member for member in members if not self.removed(member)])
        unresolved = [source.resolution for source in self.excludes
                      if source.system == system and source.resolution is not None and source.provider is None]
        if remaining and unresolved:  # an exclusion that can't be read could remove it
            return Membership(None, remaining, False, unknown + unresolved)
        return Membership(bool(remaining), remaining, not remaining, unknown)

    def left_out(self, member):
        """Whether compose.inactive false leaves a member out (one found through an import too)."""
        if not self.inactive_left_out:
            return False
        if member.provider is not None and member.concept is not None:
            return member.provider.is_inactive(member.concept)
        return bool((member.vs_concept or {}).get('inactive'))

    def merged(self, members):
        """With versionsMatch true, each code of a code system once, in the newest version that has it."""
        if self.versions_match != 'true':
            return members
        kept = {}
        for member in members:
            key = (member.system, member.code)
            if key not in kept or versions.compare(member.version or '', kept[key].version or '') > 0:
                kept[key] = member
        return list(kept.values())

    def removed(self, member):
        return any(source.removes(member) for source in self.excludes)

    def newest_first(self):
        """The includes with each code system's newest version first (compose order otherwise), so that with
        versionsMatch true a code's first member is in the newest version that has it."""
        systems = list(dict.fromkeys(source.system for source in self.includes))
        return sorted(self.includes, key=cmp_to_key(lambda left, right: (
            systems.index(left.system) - systems.index(right.system)) or (
            -versions.compare(left.version or '', right.version or '') if left.system and left.version and
            right.version else 0)))

    def walk(self):
        """Every member, each code of each version once (each code once, in its newest version, with versionsMatch
        true), as it's read: bounded by the build limit and the deadline."""
        merging = self.versions_match == 'true'
        if merging and any(source.kind == 'import' for source in self.includes):
            # an import's versions aren't known until it's read: merge what's read (within the build limit)
            return iter(self.merged(list(self.members_of(self.includes, False))))
        return self.members_of(self.newest_first() if merging else self.includes, merging)

    def members_of(self, includes, merging):
        """The includes' members, each once (each code once when merging), bounded by the build limit and the
        deadline."""
        seen, count = set(), 0
        for source in includes:
            for member in source.members():
                count += 1
                if count > self.context.build_limit:
                    raise messages.issue('error', 'too-costly', 'too-costly', 'VALUESET_TOO_COSTLY',
                                         value_set=self.url or '', limit=self.context.expansion_limit)
                if count % CHECK_EVERY == 0:
                    self.context.check_time()
                key = (member.system, member.code) if merging else (member.system, member.version, member.code)
                if key not in seen and not self.removed(member):
                    seen.add(key)
                    yield member

    def systems_for_code(self, code):
        """The code systems in which the value set holds the code (to infer a coding's system). One it includes that
        the request doesn't know stops inference (a 4xx, as the IG has it)."""
        systems = []
        for source in self.includes:
            if source.resolution is not None and source.resolution.unknown_system:
                raise messages.issue('error', 'not-found', 'not-found', 'UNABLE_TO_INFER_CODESYSTEM_UNKNOWN_SYSTEM',
                                     system=source.system)
            if source.system:
                systems.append(source.system)
            for imported in source.imports:
                if imported is not None:
                    systems += imported.systems_for_code(code)
        return [system for system in unique(systems) if self.matches(system, code).result]

    # --- what it used ---
    @property
    def issues(self):
        """What it reports (a missing import), with what the value sets it imports report, however deep."""
        found = Issues(self.own_issues)
        for imported in self.imported:
            for issue in imported.issues:
                found.add(issue)
        return found

    @property
    def missing_imports(self):
        """The imports that couldn't be found, its own and its imports', however deep."""
        found = list(self.own_missing)
        for imported in self.imported:
            found += [item for item in imported.missing_imports if item not in found]
        return found

    @property
    def closed(self):
        return all(source.closed for source in self.includes)

    @property
    def unknown(self):
        found = [source.resolution for source in [*self.includes, *self.excludes]
                 if source.resolution is not None and source.provider is None]
        for imported in self.imported:
            found += [item for item in imported.unknown if item not in found]
        return found

    @property
    def used_code_systems(self):
        own = [f'{source.system}|{source.version}' if source.version else source.system
               for source in self.includes if source.provider is not None]
        return unique([*own, *(system for imported in self.imported for system in imported.used_code_systems)])

    @property
    def used_value_sets(self):
        """The value sets it imports, by canonical, however deep: a contained one is part of this one, not used."""
        found = []
        for imported in self.imported:
            contained = getattr(imported, 'resource', None) is not None and imported.resource.container is not None
            found += [*([] if contained else [imported.canonical]), *imported.used_value_sets]
        return unique(found)

    @property
    def canonical(self):
        return self.resource.canonical

    @property
    def value_sets(self):
        """The value sets in play: this one, then those it imports."""
        own = next((item.get('valueCode') for item in self.data.get('extension') or []
                    if item.get('url') == STANDARDS_STATUS), None)
        found = [ValueSetInfo(self.url, self.version, self.data.get('status'), self.data.get('experimental'), own)]
        for imported in self.imported:
            found += [info for info in imported.value_sets if info not in found]
        return found

    @property
    def version_rules_used(self):
        return list(self.context.rules_used)
