"""
A carried value set's definition as the FHIR layer reads it beside OCL's own evaluation of it (core.fhir.workspace):
its includes and excludes, the code system version each names as the request's workspace resolves it, and the value
sets it imports, however deep. Nothing here decides what is a member: OCL's expansion does. It gives what the answers
report about the definition, and the IG's checks of it:

- Each include and exclude is a Part: its code system, resolved by the version rules (force-system-version, the
  version stated, system-version, check-system-version, the newest) to a version the workspace holds, carried, stored
  or built in, through OCL's resolution (Workspace.resolve and its version rules); or why it can't be used (an unknown
  code system or version, a supplement, content not present), as a core.fhir.engine.context.CodeSystemResolution
  words it. Its listed codes (with the value set's own display, designations and extensions for each), its filters,
  the value sets it imports (carried, built in or contained, read the same way; one OCL stores, by its row).
- Checked as it's read, as the IG makes an error of them (vs-invalid, before anything is evaluated), by OCL's own
  compose check (core.value_sets.compose, which a ValueSet write refuses with too): codes or filters with no code
  system (FHIR R4's vsd-2); an unknown modifierExtension on the compose, an include, exclude, listed code, designation
  or filter; a filter with no value; codes and filters together (vsd-3); and an import of itself, directly or through
  others (one reached by two routes is read once).
- An import that can't be found is reported (missing_imports, issues), with default-valueset-version's version when it
  named it.
- What it used: the code system versions its includes (and those of the value sets it imports) resolve to, the value
  sets it imports, the version rules that chose a version (TxContext.rules_used), and whether every include's codes can
  be listed (closed: not when it takes more of a fragment than it lists or imports).

It also holds what the operations share about a code system the request names (code_system_resolution: OCL's
resolution of it in the workspace, under the version parameters, as a CodeSystemResolution; located, has_code;
concept_reader), the definition checks (check_definition) and a filter's refusal (filter_refusal, filter_error),
which $expand, $lookup, $subsumes and $validate-code (core.fhir.workspace.membership) all read from here.
"""
from collections import namedtuple
from functools import cached_property

from django.db.models.functions import Lower
from django.db.models.lookups import In

from core.collections.evaluation import CodeReferenceBatch
from core.collections.constants import SYSTEM_VERSION, FORCE_SYSTEM_VERSION, CHECK_SYSTEM_VERSION
from core.common.utils import is_version_wildcard
from core.collections.filters import FilterRegexError, codes_ignore_case, compile_regex
from core.collections.models import Collection
from core.common.constants import HEAD
from core.fhir.engine import messages
from core.fhir.engine.context import NOT_PROCESSED, CodeSystemResolution, StoredRepository, split
from core.fhir.engine.outcome import Issues
from core.fhir.engine.params import value_set_parameters
from core.fhir.engine.resources import is_absolute_url
from core.fhir.ops.concepts import held_codes
from core.fhir.workspace.readers import Readers, readers_of
from core.fhir.workspace.workspace import stored_forms
from core.sources.models import Source
from core.value_sets.compose import MODIFIER, NO_SYSTEM, NO_VALUE, item_problems, modifier_problems

ValueSetInfo = namedtuple('ValueSetInfo', 'url version status experimental standards_status')
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
HIERARCHY_FILTERS = ('is-a', 'descendent-of', 'generalizes')


def unique(values):
    return list(dict.fromkeys(value for value in values if value))


def refused(key, expression=None, **values):
    return messages.issue('error', 'invalid', 'vs-invalid', key, expression=expression, **values)


# The kinds of compose problem the IG's checks report first, in order (core.value_sets.compose)
FIRST_REPORTED = (NO_SYSTEM, MODIFIER, NO_VALUE)


def check_definition(path, item):
    """
    An include or exclude the IG makes an error of, as OCL's own compose check finds it when a value set is written
    (core.value_sets.compose.item_problems): one check for both. Raised: codes or filters with no code system (FHIR R4's
    vsd-2: what they'd select from is undefined), else an unknown modifier extension (on it, a listed code, a
    designation or a filter), else a filter with no value, else the first other problem (codes and filters together,
    vsd-3; a listed code with no code).
    """
    raise_first(path, item, item_problems(path, item))


def check_compose(compose):
    """A carried value set's compose itself, as OCL's compose check finds it: an unknown modifier extension on it"""
    raise_first('ValueSet.compose', compose, modifier_problems('ValueSet.compose', compose))


def raise_first(path, item, problems):
    """The IG's issue for the first problem found of the first kind it reports (FIRST_REPORTED), if any"""
    if not problems:
        return
    problem = min(problems, key=lambda found: FIRST_REPORTED.index(found.kind) if found.kind in FIRST_REPORTED else len(
        FIRST_REPORTED))
    if problem.kind == NO_SYSTEM:
        raise refused('codes_need_system', path, part=path)
    if problem.kind == MODIFIER:
        raise messages.issue('error', 'business-rule', 'vs-invalid', 'VALUESET_MODIFIER_EXTENSION_UNKNOWN',
                             expression=problem.path, url=problem.values['url'])
    if problem.kind == NO_VALUE:
        raise refused('UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE', problem.path, system=item.get('system'),
                      property=problem.values['property'], op=problem.values['op'])
    raise refused('compose_invalid', problem.path, error=problem.message)


def concept_reader(context, workspace, row, url):
    """The concept reader of a source version an include was evaluated in (core.fhir.workspace.readers), one a
    request: of the carried resource it was loaded from, or of the stored version (None for a supplement, or one named
    by an OCL path, which the stored path reads)."""
    if workspace.carried_resource(row) is None and (row.is_supplement or not is_absolute_url(url)):
        return None
    return readers_of(workspace, context.deadline).provider(row.id, url, row)


def version_rule(workspace, url, stated, rules=True):
    """(the version spec a code system is resolved by, how it's chosen), in the order OCL's evaluation applies the
    request's version parameters (core.collections.version_rules): force-system-version, the version stated,
    system-version, check-system-version, the newest. Without rules (a coding's own version), the version stated."""
    given = workspace.given
    if rules and given(FORCE_SYSTEM_VERSION, url):
        return given(FORCE_SYSTEM_VERSION, url), 'forced'
    if stated:
        return stated, 'wildcard' if is_version_wildcard(stated) else 'stated'
    for name, how in ((SYSTEM_VERSION, 'default'), (CHECK_SYSTEM_VERSION, 'check')):
        if rules and given(name, url):
            return given(name, url), how
    return None, 'newest'


def resolution_of(context, workspace, url, stated, rule, found, rules=True):  # pylint: disable=too-many-arguments,too-many-locals
    """
    A code system's CodeSystemResolution: `found`, (the source version OCL resolved it to, its version as carried or
    stored), or (None, None) when it resolved to none; `rule`, (the version spec used, how it was chosen). One that
    can't be read says why: unknown (no version of the canonical, or none matching), a supplement, content not
    present; one the stored path reads has a StoredRepository and no provider.
    """
    (spec, how), (row, version) = rule, found
    values = {'spec': spec, 'how': how, 'known_versions': context.code_system_versions(url)}
    if row is None:
        supplement = next((resource for resource in workspace.resources.all('CodeSystem')
                           if resource.url == url and resource.is_supplement), None)
        if supplement is not None:
            return CodeSystemResolution(url, stated, version=supplement.version, reason='supplement', **values)
        reason = 'unknown-system' if workspace.resolve(Source, url) is None else 'unknown-version'
        return CodeSystemResolution(url, stated, reason=reason, **values)
    resource = workspace.carried_resource(row)
    values.update(version=version, resource=resource, check=context.disagreement(url, version, rules))
    if resource is not None and resource.get('content') in NOT_PROCESSED:
        return CodeSystemResolution(url, stated, reason='not-present', **values)
    if resource is None and row.is_supplement:  # never a code system to validate in or expand, here or stored
        return CodeSystemResolution(url, stated, reason='supplement', row=row, **values)
    provider = concept_reader(context, workspace, row, url)
    result = CodeSystemResolution(url, stated, provider=provider, row=None if resource else row, **values)
    result.source_version = row
    if provider is None:
        result.stored = StoredRepository(row, url, version)
    return result


def code_system_resolution(context, workspace, system, version=None, rules=True):
    """
    The code system a canonical (system, or system|version) and version name, as the request's workspace resolves it,
    under the request's version parameters (version_rule; not with rules False, for a coding's own version): a
    CodeSystemResolution, worked out once a request.
    """
    url, stated = split(system, version)
    resolved = workspace.__dict__.setdefault('code_systems', {})
    key = (url, stated, rules)
    if key not in resolved:
        spec, how = version_rule(workspace, url, stated, rules)
        row = workspace.resolve(Source, url, spec) if url else None
        resource = workspace.carried_resource(row) if row is not None else None
        version = resource.version if resource is not None else None if row is None or row.version == HEAD else \
            row.version
        resolved[key] = resolution_of(context, workspace, url, stated, (spec, how), (row, version), rules)
    return resolved[key]


def located(workspace, resolution, code):
    """The concept a code system resolution's reader has for a code, when OCL's rows of a carried code system have the
    code (has_code); else a code in one of its reserved code spaces that no concept defines (CodeSystemProvider
    .reserved); None otherwise."""
    row = getattr(resolution, 'source_version', None)
    provider = resolution.provider
    found = None if row is not None and workspace.carried_resource(row) is not None and \
        not has_code(workspace, row, code, provider) else provider.locate(code)
    return found if found is not None else provider.reserved(code)


def defined_codes(workspace, resolution, codes):
    """Those of these codes that a code system resolution's reader has a concept for, or that are in one of its reserved
    code spaces (as located finds each), with OCL's rows of them all read in one query."""
    row, provider = resolution.source_version, resolution.provider
    if workspace.carried_resource(row) is not None:
        found = Readers.held_carried(row, provider, codes)
    else:
        found = held_codes(row, codes)
    return found | {code for code in set(codes) - found if provider.reserved(code) is not None}


def has_code(workspace, version, code, provider=None):
    """Whether a source version has a code, as OCL finds one: loaded from a carried code system (`provider`, its
    reader), as its rows hold it, or in one that isn't case-sensitive as Unicode folds case (Readers.locate_carried);
    stored, in a form OCL may store it in, ignoring case where the source says it isn't case-sensitive."""
    if workspace.carried_resource(version) is not None:
        return Readers.locate_carried(version, provider, code) is not None
    concepts = CodeReferenceBatch.concepts_of(version)
    forms = stored_forms(code)
    if concepts.filter(mnemonic__in=forms).exists():
        return True
    return bool(codes_ignore_case(version)) and concepts.filter(
        In(Lower('mnemonic'), {form.lower() for form in forms})).exists()


def filter_refusal(workspace, part, resolution=None):
    """
    The IG's error for the first filter of an include (or exclude) of a carried value set that OCL can't apply to the
    code system version it's evaluated in (its own resolution's, or `resolution`'s: the include at a coding's own
    version), as OCL checks a reference's filter (get_database_filter_property): a regex that can't be run
    (filter_invalid), any other (filter_not_supported); None when it applies them all.
    """
    resolution = resolution or part.resolution
    row = getattr(resolution, 'source_version', None) if resolution is not None else None
    if not part.filters or row is None:
        return None
    version = workspace.version_loaded(part.definition.resource)
    template = next((reference for reference in workspace.item_references(version, part.data) if reference.filter),
                    None)
    if template is None:
        return None
    template.set_evaluation(workspace.evaluation)
    return next((filter_error(part, index) for index, entry in enumerate(part.filters)
                 if template.get_database_filter_property(entry, [row])[1]), None)


def filter_error(part, index):
    """The IG's error for a filter of an include (or exclude) OCL can't apply: a regex that can't be run
    (filter_invalid), any other (filter_not_supported), at the filter"""
    entry = part.filters[index]
    values = {'system': part.system, 'property': entry.get('property'), 'op': entry.get('op'),
              'value': entry.get('value')}
    where = f'{part.path}.filter[{index}]'
    if entry.get('op') == 'regex':
        try:
            compile_regex(entry.get('value'))
        except FilterRegexError as error:
            return refused('filter_invalid', where, error=str(error), **values)
    return refused('filter_not_supported', where, **values)


class Part:  # pylint: disable=too-many-instance-attributes
    """One include or exclude of a carried value set."""

    def __init__(self, definition, role, index, data):
        self.definition, self.role, self.data = definition, role, data
        self.path = f'ValueSet.compose.{role}[{index}]'
        self.system, self.version_stated = data.get('system'), data.get('version')
        self.concepts, self.filters = data.get('concept') or [], data.get('filter') or []
        self.kind = 'import' if not self.system else 'concept' if self.concepts else \
            'filter' if self.filters else 'system'
        self.hierarchical = self.kind == 'system' or (
            self.kind == 'filter' and any(item.get('op') in HIERARCHY_FILTERS for item in self.filters))
        check_definition(self.path, self.data)
        self.resolution = self.code_system()
        provider = self.provider
        fold = provider is not None and not provider.is_case_sensitive()
        self.enumerated = {(item['code'].casefold() if fold else item['code']): item for item in self.concepts
                           if isinstance(item.get('code'), str)}
        self.imports = [definition.import_of(reference) for reference in data.get('valueSet') or []]

    @property
    def provider(self):
        return self.resolution.provider if self.resolution else None

    @property
    def version(self):
        return self.resolution.version if self.resolution else None

    def code_system(self):
        """Its code system, as the request's workspace resolves it under the version parameters
        (code_system_resolution); a version a parameter chose is noted for $expand to echo (TxContext.rules_used)"""
        if not self.system:
            return None
        context = self.definition.reader.context
        resolution = code_system_resolution(context, self.definition.reader.workspace, self.system,
                                            self.version_stated)
        if getattr(resolution, 'source_version', None) is not None:
            context.note_rules(resolution.system, resolution.how)
        return resolution

    def entry_for(self, code):
        """The value set's own entry for a code it lists (its display, designations, extensions), or None."""
        provider = self.provider
        return self.enumerated.get(code.casefold() if provider is not None and not provider.is_case_sensitive()
                                   else code)

    def lists(self, code):
        """Whether it could have selected the code: any code, unless it lists codes."""
        return not self.concepts or self.entry_for(code) is not None

    @property
    def closed(self):
        """Whether its codes can all be listed: not when an import's can't, nor when it takes more of a fragment
        code system than the codes it lists or an imported value set bounds (the fragment can have others)."""
        for item in self.imports:
            if item is not None and not item.closed:
                return False
        bounded = bool(self.concepts) or any(item is not None for item in self.imports)
        return not (self.provider is not None and self.provider.content_mode() == 'fragment' and not bounded)


class StoredImport:  # pylint: disable=too-few-public-methods
    """A value set OCL stores that a carried one imports, by its row: what a definition reports of it."""
    closed, includes, excludes, imported, own_missing, own_issues, resource = True, [], [], [], [], Issues(), None

    def __init__(self, row, url):
        self.row = row
        self.url, self.version = url or row.canonical_url or row.uri, row.version
        self.canonical = f'{self.url}|{self.version}' if self.version else self.url
        status = 'retired' if row.retired else 'active' if row.released else 'draft'
        self.own_value_sets = [ValueSetInfo(self.url, self.version, status, bool(row.experimental), None)]
        self.own_code_systems = []


class Definition:  # pylint: disable=too-many-instance-attributes
    """A carried value set (a TxResource) as the request reads its definition (`reader`: a DefinitionReader)."""

    def __init__(self, reader, value_set, chain=()):
        self.reader, self.resource, self.data = reader, value_set, value_set.data
        self.url, self.version = value_set.url, value_set.version
        self.key = self.key_of(value_set)
        self.chain = (*chain, self.key)
        self.own_issues = Issues()
        self.own_missing = []  # (url, version, whether default-valueset-version named it)
        compose = self.data.get('compose') if isinstance(self.data.get('compose'), dict) else {}
        check_compose(compose)
        self.inactive_left_out = compose.get('inactive') is False
        self.versions_match = next((str(value).lower() for name, value in value_set_parameters(value_set)
                                    if name == 'versionsMatch'), None)
        self.imported = []
        self.includes = [Part(self, 'include', index, item) for index, item in enumerate(compose.get('include') or [])]
        self.excludes = [Part(self, 'exclude', index, item) for index, item in enumerate(compose.get('exclude') or [])]

    @staticmethod
    def key_of(resource):
        """What identifies a value set in a chain of imports."""
        if resource.container is not None:
            return f'{Definition.key_of(resource.container)}#{resource.id}'
        return resource.canonical or f'#{id(resource.data)}'

    def import_of(self, reference):
        """The value set an include or exclude imports (a Definition or a StoredImport), or None, reported. One reached
        by several routes is read once a request."""
        context, workspace = self.reader.context, self.reader.workspace
        context.check_time()
        pinned = url = None
        if isinstance(reference, str) and reference.startswith('#'):
            target = self.resource.contained(reference)
        else:
            url, version = split(reference, None)
            if not version:
                version = pinned = context.params.default_value_set_versions.get(url)
            row = workspace.resolve(Collection, url, version) if url else None
            target = workspace.carried_resource(row) if row is not None else None
            if row is not None and target is None:
                target = StoredImport(row, url)
        if target is None:
            named = f'{url}|{pinned}' if pinned else reference
            self.own_issues.add(messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_',
                                               value_set=named))
            self.own_missing.append(split(named, None) + (bool(pinned),))
            return None
        if pinned:
            entry = ('default-valueset-version', f'{url}|{pinned}')
            if entry not in context.rules_used:
                context.rules_used.append(entry)
        if not isinstance(target, StoredImport):
            key = self.key_of(target)
            if key in self.chain:
                raise messages.issue('error', 'processing', 'vs-invalid', 'VALUESET_CIRCULAR_REFERENCE',
                                     value_set=reference)
            if key not in self.reader.definitions:
                self.reader.definitions[key] = Definition(self.reader, target, self.chain)
            target = self.reader.definitions[key]
        self.imported.append(target)
        return target

    # --- what it reaches ---
    def reachable(self):
        """This value set and those it imports, however deep, depth first, each once however many routes reach it."""
        seen, stack = set(), [self]
        while stack:
            current = stack.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            yield current
            stack.extend(reversed(current.imported))

    def parts(self):
        """Every include and exclude of this value set and of those it imports, each once."""
        for current in self.reachable():
            yield from current.includes
            yield from current.excludes

    @property
    def issues(self):
        found = Issues()
        for current in self.reachable():
            for issue in current.own_issues:
                found.add(issue)
        return found

    @property
    def missing_imports(self):
        found = list(self.own_missing)
        for current in self.reachable():
            found += [item for item in current.own_missing if item not in found]
        return found

    @cached_property
    def closed(self):
        self.reader.context.check_time()
        return all(part.closed for part in self.includes)

    @property
    def own_code_systems(self):
        return [f'{part.system}|{part.version}' if part.version else part.system
                for part in self.includes if part.provider is not None]

    @property
    def used_code_systems(self):
        return unique([system for current in self.reachable() for system in current.own_code_systems])

    @property
    def used_value_sets(self):
        """The value sets it imports, by canonical, however deep: a contained one is part of this one, not used."""
        return unique([current.canonical for current in self.reachable() if current is not self and not (
            current.resource is not None and current.resource.container is not None)])

    @property
    def canonical(self):
        return self.resource.canonical

    @property
    def value_sets(self):
        found = []
        for current in self.reachable():
            found += [info for info in current.own_value_sets if info not in found]
        return found

    @property
    def own_value_sets(self):
        own = next((item.get('valueCode') for item in self.data.get('extension') or []
                    if item.get('url') == STANDARDS_STATUS), None)
        return [ValueSetInfo(self.url, self.version, self.data.get('status'), self.data.get('experimental'), own)]

    @property
    def version_rules_used(self):
        return list(self.reader.context.rules_used)


class DefinitionReader:  # pylint: disable=too-few-public-methods
    """Reads the definitions of one request's carried value sets: its TxContext and its open workspace, each value set
    once."""

    def __init__(self, context, workspace):
        self.context, self.workspace = context, workspace
        self.definitions = {}

    def read(self, value_set):
        key = Definition.key_of(value_set)
        if key not in self.definitions:
            self.definitions[key] = Definition(self, value_set)
        return self.definitions[key]
