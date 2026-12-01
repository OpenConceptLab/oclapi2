"""
ValueSet $expand of a value set the request carries (tx-resource, or the valueSet input), as the HL7 Terminology
Ecosystem IG sets it out (requirements.md, $expand): an adapter over OCL's own evaluation. The request's workspace
(core.fhir.workspace) loads what it carries into OCL's tables and builds the value set's OCL expansion (its includes,
excludes and imports, under the request's version parameters, two versions of a code system kept apart); its members
are the expansion's. The answer is an R5-shaped ValueSet; core.fhir.engine.r4 writes it as R4. A url naming a value set
OCL stores, which the request doesn't carry, is the stored path's: it is handed back (StoredRepository) before anything
is expanded.

- The definition (core.fhir.engine.definition) is read first, and checked as the IG has it: an unknown
  modifierExtension, a filter with no value, an import of itself. Then OCL's expansion is built, and the request's own
  narrowing applies to its members: activeOnly drops inactive codes, excludeNotForUI abstract ones; filter keeps the
  codes whose display or a designation, in the language searched, has a word starting with each word of the filter
  (the language searched: the first display language asked for that the code system has, else its own).
- What can't be expanded fails: a code system (or version) an include or exclude names that the request can't resolve
  (UNKNOWN_CODESYSTEM_VERSION_EXP when other versions are known), one check-system-version disagrees with
  (VALUESET_VERSION_CHECK), an import that can't be found (VS_EXP_IMPORT_UNK_PINNED when default-valueset-version
  named it), a filter OCL can't apply, a supplement the request names (useSupplement) or the value set declares
  (valueset-supplement) that applies to none of the code system versions it used (VALUESET_SUPPLEMENT_MISSING), and
  a carried global supplement of a code system a stored value set it imports holds, which isn't supported yet.
- Supplements: those named, those the value set declares and the global ones the request carries apply to the code
  system versions they supplement (ExpansionEvaluation.supplements_for); each code is written from OCL's merged concept
  (core.fhir.engine.supplemented), and each supplement OCL's expansion recorded is a used-supplement.
- The size: count / offset page the members; with no count, more than the expansion limit (FHIR_TX_EXPANSION_LIMIT, or
  a lower X-TOO-COSTLY-THRESHOLD) is too costly (VALUESET_TOO_COSTLY), and a page holds at most that many. total is
  given when every member was read.
- Each code is read through its code system's reader (core.fhir.workspace.readers: a carried one's resource, a stored
  one's row). A code of a code system the request carries is written as below, with the value set's own entry for it
  when an include that could have selected it lists it; a code of one OCL stores, as stored $expand lists it
  (core.fhir.ops.concepts.stored_member: in the release it's reported in, its display in the first display language
  asked, its names as designations with includeDesignations), so it reads the same whichever $expand lists it, except
  that, as for every code, its version is given only when the expansion holds more than one version of its system.
- The hierarchy: members an include of a whole code system (without a text filter) or a hierarchy filter (is-a,
  descendent-of, generalizes) of the value set itself could have selected nest under their nearest ancestor in the
  expansion, as the code system states its hierarchy; others (those an imported value set adds among them), and every
  member when excludeNested is true, the expansion is paged or the value set excludes anything, are flat.
- Each carried code: system, version (when the value set names more than one version of its system), code, display
  (the best one for the display languages; none when none fits a language asked for without a fallback), abstract (not
  selectable), inactive, designations (includeDesignations, or the designation tokens asked for), the value set's
  own extensions on an enumerated concept (and the code system's rendering ones), and properties: order, label and
  weight (from those extensions), status when the code has one (an inactive code always says why), and those asked
  for (the property input, and the value set's compose.property, `*` for all the code system defines; definition
  reads the concept's definition). A property the code system doesn't know is left out. expansion.property declares
  the properties returned, with their uri when known.
- expansion.parameter: the inputs the request gave, the display language wherever it came from, versionsMatch when it
  took effect, and the version rules that chose a version; then what the expansion used: used-codesystem
  (url|version, an excluded version's too), used-valueset, used-fragment, and a warning-<status> for a code system
  that is draft, experimental, deprecated or withdrawn, and for a value set that is deprecated or withdrawn.
- The value set's metadata is repeated, its definition (its extensions, compose and contained) only with
  includeDefinition.
- An expansion that is knowingly incomplete (a fragment, or every code of a code system's reserved code spaces) is
  marked unclosed, with the reason.
- A code a value set lists in a reserved code space that no concept defines is a member (OCL's expansion holds it):
  written with the names of the extension-codes supplement in use that defines it, else its space's default display
  (core.fhir.engine.supplemented).
"""
import datetime
import re
import uuid
from collections import namedtuple
from functools import cached_property, cmp_to_key

from core.collections.constants import UNRESOLVED_FILTER_TYPE, VERSION_CHECK_FAILED_TYPE
from core.collections.models import Collection
from core.fhir.engine import messages
from core.fhir.engine.api import CONCEPT_PROPERTIES
from core.fhir.engine.context import StoredRepository
from core.fhir.engine import versions
from core.fhir.engine.definition import Definition, DefinitionReader, StoredImport, filter_error, filter_refusal
from core.fhir.engine.designations import Designations, DesignationUse, token_matches
from core.fhir.engine.params import value_set_parameters
from core.fhir.engine.supplemented import check_imports, require_applied, used_supplements
from core.fhir.ops.concepts import listed_concepts, listed_entry, stored_member, with_listed
from core.fhir.stored import StoredCodeSystemProvider, StoredValueSet, expansion_entry
from core.fhir.workspace.readers import readers_of
from core.fhir.workspace.workspace import stored_forms
from core.fhir.workspace.requests import request_workspace

UNCLOSED = 'http://hl7.org/fhir/StructureDefinition/valueset-unclosed'
UNCLOSED_REASON = 'http://hl7.org/fhir/StructureDefinition/valueset-unclosed-reason'
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
# The value set's own extensions on an enumerated concept that an expansion repeats on the code
SD = 'http://hl7.org/fhir/StructureDefinition'
RENDERING = (f'{SD}/rendering-style', f'{SD}/rendering-xhtml')
ECHOED_EXTENSIONS = (f'{SD}/valueset-deprecated', STANDARDS_STATUS, f'{SD}/valueset-concept-definition', *RENDERING)
# A concept's order, label and weight, from the value set's own extensions on it, else the code system's: each is an
# expansion property (code, concept-properties uri, value type), as R5 reads them
EXTENSION_PROPERTIES = (
    ('order', 'order', 'valueDecimal', (f'{SD}/valueset-conceptOrder', f'{SD}/codesystem-conceptOrder')),
    ('label', 'label', 'valueString', (f'{SD}/valueset-label', f'{SD}/codesystem-label')),
    ('weight', 'itemWeight', 'valueDecimal', (f'{SD}/itemWeight',)),
)
# The value set's metadata the expansion repeats (its narrative is left out, and its definition but with
# includeDefinition)
METADATA = ('id', 'language', 'url', 'version', 'name', 'title', 'status', 'experimental', 'date', 'publisher')
WORD = re.compile(r'\w+', re.UNICODE)
MAX_NESTING = 50  # an expansion's hierarchy deeper than this is written flat
# The inputs an expansion repeats in expansion.parameter, with the type each is repeated as
ECHOED_INPUTS = {
    'activeOnly': 'valueBoolean', 'excludeNested': 'valueBoolean', 'excludeNotForUI': 'valueBoolean',
    'includeDesignations': 'valueBoolean',
    'includeDefinition': 'valueBoolean', 'count': 'valueInteger', 'offset': 'valueInteger', 'filter': 'valueString',
    'displayLanguage': 'valueCode', 'designation': 'valueString',
}


def now_instant():
    """The time now, as a FHIR instant (UTC, milliseconds)."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def standard_uri(code):
    return f'{CONCEPT_PROPERTIES}#{code}'


# A member as it's written: its code system, version and code; the provider of its code system version and its concept
# there (core.fhir.workspace.readers); the value set's own entry for it when an include that could have selected it
# lists it; and that include (a core.fhir.engine.definition.Part), or None
Member = namedtuple('Member', 'system version code provider concept vs_concept source')


def target_value_set(parameters, context, workspace):
    """The value set to expand: the valueSet input, else the one url (and valueSetVersion) names, as the workspace
    resolves it (carried, then stored, then built in); or the StoredRepository the stored path answers for."""
    inline = context.resources.inline_value_set
    if inline is not None:
        return inline
    url, _, piped = (parameters.text('url') or '').partition('|')
    if not url:
        raise messages.issue('error', 'required', 'invalid-data', 'expand_no_value_set', expression='url',
                             http_status=400)
    version = parameters.text('valueSetVersion') or piped or None
    found = workspace.resolve(Collection, url, version)
    if found is None:
        raise messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_', expression='url',
                             http_status=404, value_set=f'{url}|{version}' if version else url)
    resource = workspace.carried_resource(found)
    return resource if resource is not None else StoredRepository(found, url, version)


def flag(value):
    """An expansion parameter's value as a boolean, whatever type it came as; None when it isn't one."""
    if isinstance(value, bool):
        return value
    return {'true': True, 'false': False}.get(str(value).strip().lower()) if value is not None else None


def words(text):
    return [word.lower() for word in WORD.findall(text or '')]


def canonical_of(part):
    """An include's (or exclude's) code system as a canonical, with the version it resolved to when it did."""
    version = part.resolution.version if part.resolution is not None else None
    return f'{part.system}|{version}' if version else part.system


def is_genuine(entry, recorded):
    """
    Whether what a stored import evaluated again for the request couldn't resolve (an entry, as its caller may read
    it) is what stored $expand would answer so too: what the request's version parameters caused there (a version none
    names exists, a failed version check), or what its stored expansion `recorded` when it was built. Anything else it
    alone met is a version the request's caller isn't shown, answered as not found (ExpansionEvaluation.hides), or one
    gone since: it leaves no trace, as stored $expand shows only what the caller is shown. One whose route the caller
    can't view (no url left) leaves none either.
    """
    def key(item):
        return item.get('type'), item.get('url'), item.get('version')

    return bool(entry.get('url')) and bool(
        entry.get('parameter') or entry.get('type') == VERSION_CHECK_FAILED_TYPE or
        key(entry) in {key(item) for item in recorded or []})


def missed_through(entry, recorded):
    """Whether a stored import evaluated again couldn't reach a value set it imports (entry) that its stored
    expansion recorded diagnostics through (their via, or on their via_path): what stored $expand answers for them
    (redacted for its caller) still holds there"""
    if entry.get('type') != 'reference.valueset' or not entry.get('url'):
        return False
    url, _, version = entry['url'].partition('|')

    def matches(item, step):  # step: [url as written (maybe with |version), the namespace it resolved in]
        step_url, _, step_version = (step[0] or '').partition('|')
        if step_url != url:
            return False
        if not version or step_version:
            return not version or step_version == version
        # a route naming no version: the release it recorded reaching, against the one the miss names
        return version in set(Collection.objects.filter(id__in=item.get('via_versions') or []).values_list(
            'version', flat=True))

    return any(matches(item, step) for item in recorded or []
               for step in [[item.get('via')], *(item.get('via_path') or [])] if step and step[0])


def refuse_stored_supplements(context, definition):
    """A carried global supplement of a code system a stored value set the definition imports holds members of is
    refused, as OCL doesn't present stored content supplemented yet (context.refuse_stored_supplements). Each stored
    import is checked once, within the request's time."""
    for current in definition.reachable():
        context.check_time()
        if isinstance(current, StoredImport):
            context.refuse_stored_supplements(StoredValueSet(StoredRepository(current.row, current.url), context))


def refuse_supplements(context, definition):
    """A supplement a carried value set, or one it imports, would use is refused (context.refuse_supplements); for a
    stored import, a global one of a code system its stored expansion holds. Each value set is checked once, within
    the request's time."""
    for current in definition.reachable():
        context.check_time()
        if isinstance(current, StoredImport):
            context.refuse_stored_supplements(StoredValueSet(StoredRepository(current.row, current.url), context))
        else:
            context.refuse_supplements(current.resource, [
                canonical_of(part) for part in [*current.includes, *current.excludes] if part.system])


class TextFilter:  # pylint: disable=too-few-public-methods
    """The filter input: each of its words must start a word of a code's display or of one of its designations, in
    the language searched."""

    def __init__(self, text, languages):
        self.words = words(text)
        self.languages = languages

    def search_language(self, provider, designations):
        """The language searched for a code system: the first language asked for that it has text in, else its own."""
        held = {(item.language or '').lower() for item in designations}
        own = (provider.default_language() or '').lower()
        held.add(own)
        for language in getattr(self.languages, 'languages', None) or []:
            code = (language.code or '').lower()
            if code and code != '*' and (code in held or code.split('-')[0] in {tag.split('-')[0] for tag in held}):
                return code
        return own

    def matches(self, provider, concept, display):
        if not self.words:
            return True
        designations = list(provider.designations(concept))
        language = self.search_language(provider, designations)
        own = (provider.default_language() or '').lower()
        texts = [item.value for item in designations
                 if ((item.language or own).lower() == language
                     or (item.language or own).lower().split('-')[0] == language.split('-')[0])]
        if (not language or language == own) and display:
            texts.append(display)
        held = [words(item) for item in texts]
        return all(any(word.startswith(wanted) for text in held for word in text) for wanted in self.words)


class Expansion:  # pylint: disable=too-many-instance-attributes
    """One $expand of a value set."""

    def __init__(self, parameters, context, value_set, workspace):  # pylint: disable=too-many-arguments
        self.parameters, self.context, self.value_set, self.workspace = parameters, context, value_set, workspace
        self.params = context.params
        self.own_parameters = value_set_parameters(value_set)
        self.languages = self.params.working_languages(value_set)
        self.readers = readers_of(workspace, context.deadline)
        self.definition = DefinitionReader(context, workspace).read(value_set)
        self.asked_properties = self.properties_asked()
        self.declared = {}  # property code -> its uri (None when it has none), in the order first returned
        self.versions = {}  # system -> the versions of it the expansion holds
        self.built = None  # the members of OCL's expansion (evaluated)
        self.expansion = None  # OCL's expansion of the value set, once built (evaluated)
        self.truncated = False  # whether evaluated() read only up to a page, of more than the build limit

    # --- the inputs ---
    def own(self, name):
        """A value set expansion parameter's value, or None."""
        return next((value for key, value in self.own_parameters if key == name), None)

    def boolean(self, name):
        """A boolean input as the request gives it, else as the value set's own expansion parameter does."""
        value = self.parameters.boolean(name)
        return flag(self.own(name)) if value is None else value

    def properties_asked(self):
        asked = list(self.params.properties)
        compose = self.value_set.data.get('compose') or {}
        asked += [code for code in compose.get('property') or [] if isinstance(code, str)]
        return asked

    # --- the members ---
    def members(self):
        """
        The members, as the request narrows them, each once, read no further than one past the expansion limit after
        the offset (enough for a total, and for too costly when there is no count); and whether all were read.
        """
        active_only = self.boolean('activeOnly') is True
        not_for_ui = self.boolean('excludeNotForUI') is True
        text = TextFilter(self.params.filter, self.languages)
        enough = (self.params.offset or 0) + self.context.expansion_limit + 1
        kept, seen = [], set()
        members = self.evaluated()
        complete = not self.truncated
        for member in members:
            self.context.check_time()
            if active_only and self.is_inactive(member) or not_for_ui and self.is_abstract(member):
                continue
            key = (member.system, member.version, member.code)
            if key in seen or text.words and not self.text_matches(text, member):
                continue
            seen.add(key)
            kept.append(member)
            if len(kept) >= enough:
                complete = False
                break
        # a paged expansion keeps the members' order, so its pages don't depend on where each starts
        paged = self.params.count is not None or self.params.offset is not None
        return (kept if paged else self.same_codes_together(kept)), bool(text.words), complete

    def evaluated(self):
        """
        OCL's expansion of the value set, built in the workspace once a request: its members, each with the include
        that selected it (sources_of), in the order a walk of the definition gives (order_of). A stored value set it
        imports must be one stored $expand could serve, as OCL reads it (check_stored_import). A filter OCL couldn't
        apply fails it (raise_filter_errors). More than the build limit is too costly, unless the request asks only for
        a page of a value set of one include (windowed): then only its first members, in its code system's order, up
        to the page are read, and the expansion isn't complete.
        """
        if self.built is None:
            for current in self.definition.reachable():
                for imported in current.imported:  # a carried one's (a stored one's are OCL's to evaluate)
                    if isinstance(imported, StoredImport):
                        self.check_stored_import(self.workspace.version_loaded(current.resource), imported)
            expansion = self.expansion = self.workspace.expand(self.value_set)
            self.check_supplements()  # a missing supplement before a filter error it would cause
            self.raise_filter_errors()
            if expansion.concepts.count() > self.context.build_limit:  # one count, before any row is read
                if not self.windowed():
                    raise self.too_costly()
                rows = self.workspace.member_entries(expansion, first=self.page_end())
                self.truncated = True
            else:
                rows = self.workspace.member_entries(expansion)
                if len(rows) > self.context.build_limit:
                    raise self.too_costly()
            sources = self.sources_of(rows)
            ordered = sorted(rows, key=lambda row: self.order_of(row, sources[(row.system, row.version, row.code)]))
            self.built = []
            for read in self.readers.members(ordered):
                part = sources[(read.system, read.version, read.code)]
                entry = part.entry_for(read.code) if part is not None and part.concepts else None if \
                    part is not None else self.stored_import_entry(read)
                self.built.append(Member(read.system, read.version, read.code, read.provider, read.concept, entry,
                                         part))
        return self.built

    @cached_property
    def stored_listed(self):
        """For each include of stored value sets alone (no code system), one of which lists codes with details: [(the
        listed entries, the expansion the request read)] of each value set it imports (stored_import_entry)"""
        found = []
        for current in self.definition.reachable():
            for part in getattr(current, 'includes', ()):
                if part.system or not part.imports or not all(isinstance(item, StoredImport) for item in part.imports):
                    continue
                listed = [listed_concepts(imported.row) for imported in part.imports]
                if any(listed):
                    importer = self.workspace.version_loaded(current.resource)
                    found.append([(entries, self.workspace.import_of(importer, imported.row).expansion_of(
                        imported.row)) for entries, imported in zip(listed, part.imports)])
        return found

    def stored_import_entry(self, read):
        """
        The entry for a member only stored value sets it imports hold: the value set's own entry for the code
        (core.fhir.ops.concepts.listed_entry) of the first include of stored value sets that selected the member (each
        it imports holds it, as the request read them: an intersection) and one of whose value sets lists it with
        details, the first such; as a carried import's member takes its include's. None when no such include lists it.
        Each value set's entries are read once (one query each, for one created through FHIR only), and whether it
        holds a member only for a member one of them lists.
        """
        concept_id = read.row.concept_id
        if concept_id is None:
            return None
        ignore_case = not read.provider.is_case_sensitive()
        for imports in self.stored_listed:
            entries = [listed_entry(listed, read.system, read.code, read.version, ignore_case)
                       for listed, _ in imports]
            if any(entry is not None for entry in entries) and all(
                    expansion is not None and expansion.concepts.filter(id=concept_id).exists()
                    for _, expansion in imports):
                return next(entry for entry in entries if entry is not None)
        return None

    def check_stored_import(self, importer, imported):
        """
        Stored $expand's 422 for a stored value set a loaded one imports that it couldn't serve, as OCL's evaluation
        of the import reads it (Workspace.import_of): its default expansion as it is (stored_expansion), or, its
        references evaluated again under the request's version parameters, the first of what that evaluation couldn't
        resolve that stored $expand would answer so too (genuine), and a failed version check as a carried include's is
        (check_code_systems). A loop is vs-invalid; one evaluated again over content the request carries is refused
        (Workspace.refuse_from_stored).
        """
        from core.fhir.ops.expand import first_shown, unresolved  # pylint: disable=import-outside-toplevel
        imports = self.workspace.import_of(importer, imported.row)
        expansion = imports.expansion_of(imported.row)
        if imported.row.id not in imports.reporting_ids:
            StoredValueSet(StoredRepository(imported.row, imported.url), self.context).expander()
        elif expansion.unresolved_repo_versions:
            stored = imported.row.expansion if imported.row.expansion_uri else None
            recorded = stored.unresolved_repo_versions if stored else []
            if any(missed_through(entry, recorded) for entry in expansion.unresolved_repo_versions):
                # an import it can't reach still carries what was recorded through it: stored $expand's own 422
                StoredValueSet(StoredRepository(imported.row, imported.url), self.context).expander()
            resolver = self.context.stored.resolver
            entries = zip(expansion.get_unresolved_repo_versions_for(resolver.user),
                          expansion.unresolved_repo_versions)  # as the caller may read each, and as recorded
            entry = first_shown(stored, imported.row, resolver, (
                (entry, original) for entry, original in entries if is_genuine(entry, recorded)))
            if entry is None:
                return
            if entry.get('type') == VERSION_CHECK_FAILED_TYPE and all(
                    entry.get(key) for key in ('system', 'version', 'check')):  # unless hidden from the caller
                raise messages.issue('error', 'exception', 'version-error', 'VALUESET_VERSION_CHECK',
                                     version=entry.get('version'), system=entry.get('system'), check=entry.get('check'))
            raise unresolved(entry, imported.row)

    def too_costly(self):
        return messages.issue('error', 'too-costly', 'too-costly', 'VALUESET_TOO_COSTLY',
                              value_set=self.value_set.url or '', limit=self.context.expansion_limit)

    def windowed(self):
        """Whether the request asks for a page of the members as they are (a count of at least one, as count=0 asks
        for the total; nothing that narrows them: activeOnly, excludeNotForUI, a text filter), of a value set of one
        include of a code system that lists no codes, whose members a walk gives in its code system's order."""
        includes = self.definition.includes
        return bool(self.params.count) and not self.params.filter and self.boolean('activeOnly') is not True \
            and self.boolean('excludeNotForUI') is not True and len(includes) == 1 and bool(includes[0].system) \
            and not includes[0].concepts

    def page_end(self):
        """How many members a page reaches, and one past it"""
        return (self.params.offset or 0) + min(self.params.count, self.context.expansion_limit) + 1

    def sources_of(self, rows):
        """
        {(system, version, code): the include that selected it} for members (MemberRows): of the value set's own
        includes, else of those of a value set it imports, the first of the member's code system and version that
        could have (listing its code, when it lists codes); None for a member only a stored value set it imports
        holds. Where more than one could have, as selected_by() settles it.
        """
        found, ambiguous = {}, set()
        for row in rows:
            key = (row.system, row.version, row.code)
            if key not in found:
                candidates = [part for definition in self.definition.reachable() for part in definition.includes
                              if part.system == row.system and part.version == row.version and part.lists(row.code)]
                found[key] = candidates[0] if candidates else None
                if len(candidates) > 1:
                    ambiguous.add(key)
        found.update(self.selected_by(self.definition, ambiguous, frozenset()))
        return found

    def selected_by(self, definition, wanted, seen):
        """
        {(system, version, code): the include that selected it} for members of a carried value set (`wanted`): each of
        its includes evaluated alone by OCL, once for all of them (narrowed to their codes), in order, the first that
        holds a member taking it; one of imported value sets alone passes those it holds on to the first of them, as a
        walk of the definition reads its members, however deep.
        """
        if not wanted or id(definition) in seen or not isinstance(definition, Definition):
            return {}
        seen = seen | {id(definition)}
        version = self.workspace.version_loaded(definition.resource)
        codes = {form for _, _, code in wanted for form in stored_forms(code)}
        found, remaining = {}, set(wanted)
        for part in definition.includes:
            if not remaining:
                break
            self.context.check_time()
            expansion = self.workspace.evaluate(version, self.workspace.item_references(version, part.data), codes)
            held = remaining & set(self.workspace.members(expansion))
            remaining -= held
            if part.system:
                found.update((key, part) for key in held)
            elif part.imports:
                found.update(self.selected_by(part.imports[0], held, seen))
        return found

    @cached_property
    def positions(self):
        """{id(a value set it imports, however deep): the index of the value set's own include that first imports it}"""
        found = {}
        for index, part in enumerate(self.definition.includes):
            for imported in part.imports:
                for reached in imported.reachable() if isinstance(imported, Definition) else [imported]:
                    found.setdefault(id(reached), index)
        return found

    def order_of(self, row, part):
        """
        Where a member (its MemberRow, and the include that selected it) comes, as a walk of the definition has them:
        by the value set's own include it's from (or that imports the value set it's from), then as that include lists
        codes, else in its code system's order (the order its rows were loaded or stored in).
        """
        includes = self.definition.includes
        if part is None:
            position = len(includes)
        elif part.definition is self.definition:
            position = includes.index(part)
        else:
            position = self.positions.get(id(part.definition), len(includes))
        entry = part.entry_for(row.code) if part is not None and part.concepts else None
        listed = next((index for index, item in enumerate(part.concepts) if item is entry), 0) if entry else 0
        return position, listed, row.concept_id is None, row.concept_id or 0  # a reserved code has no concept

    def raise_filter_errors(self):
        """A filter OCL couldn't apply to a code system the value set (or one it imports) includes fails the
        expansion, as the definition's error it is: a regex that can't be run (filter_invalid), any other one
        (filter_not_supported). Which one, of the include OCL recorded it for, is OCL's own check of each filter in
        the version evaluated (filter_refusal)."""
        built = [self.workspace.built.get(getattr(self.workspace.version_loaded(current.resource), 'id', None))
                 for current in self.definition.reachable() if current.resource is not None]
        for expansion in built:
            for entry in (expansion.unresolved_repo_versions or []) if expansion is not None else []:
                if entry.get('type') != UNRESOLVED_FILTER_TYPE:
                    continue
                for unapplied in entry.get('filter') or []:
                    found = self.filter_part(entry.get('url') or '', unapplied)
                    if found is not None:
                        raise filter_refusal(self.workspace, found[0]) or filter_error(*found)

    def filter_part(self, expression, unapplied):
        """(the include or exclude, the index of its filter) an unapplied filter entry {property, op} comes from"""
        for part in self.definition.parts():
            for index, item in enumerate(part.filters):
                if part.system and part.system in expression and (item.get('property'), item.get('op')) == (
                        unapplied.get('property'), unapplied.get('op')):
                    return part, index
        return None

    @staticmethod
    def same_codes_together(members):
        """The members in order, but a code held in several versions of its system listed where the first of them
        was: those from an include that states its version first, the newest stated first."""
        groups, order = {}, []
        for member in members:
            key = (member.system, member.code)
            if key not in groups:
                order.append(key)
                groups[key] = []
            groups[key].append(member)

        def stated_first(left, right):
            left_stated, right_stated = (getattr(item.source, 'version_stated', None) for item in (left, right))
            if left_stated and right_stated:
                return versions.compare(right_stated, left_stated)
            return (not left_stated) - (not right_stated)
        return [member for key in order for member in sorted(groups[key], key=cmp_to_key(stated_first))]

    def raise_errors(self):
        """A value set the definition imports that can't be found fails the expansion (VS_EXP_IMPORT_UNK_PINNED when
        default-valueset-version named its version), as do the definition's other errors: the first, with the rest."""
        missing = self.definition.missing_imports  # its own and its imports', however deep
        errors = [messages.issue('error', 'not-found', 'not-found', 'VS_EXP_IMPORT_UNK_PINNED', value_set=url,
                                 version=version) if pinned else
                  messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_',
                                 value_set=f'{url}|{version}' if version else url)
                  for url, version, pinned in missing]
        errors += [issue for issue in self.definition.issues if issue.severity in ('error', 'fatal')
                   and not (missing and issue.message_id == 'Unable_to_resolve_value_Set_')]
        if errors:
            first = errors[0]
            first.extra = [*first.extra, *errors[1:]]
            raise first

    def check_code_systems(self):
        """A code system the value set (or one it imports) includes or excludes that can't be used fails the expansion:
        unknown, a version it doesn't have (UNKNOWN_CODESYSTEM_VERSION_EXP), one check-system-version disagrees with
        (VALUESET_VERSION_CHECK), a supplement, or content not present."""
        for part in self.definition.parts():
            resolution = part.resolution
            if resolution is not None and resolution.check:
                wanted, chosen = resolution.check
                raise messages.issue('error', 'exception', 'version-error', 'VALUESET_VERSION_CHECK',
                                     version=chosen, system=resolution.system, check=wanted)
            if resolution is not None and resolution.provider is None and resolution.stored is None:
                if resolution.reason == 'unknown-version' and resolution.known_versions:
                    raise messages.issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION_EXP',
                                         system=resolution.system, version=resolution.spec or resolution.stated,
                                         known=resolution.known_versions)
                issue = resolution.issue()
                if issue is not None:
                    raise issue

    @staticmethod
    def is_abstract(member):
        return member.provider.is_abstract(member.concept)

    @staticmethod
    def is_inactive(member):
        return member.provider.is_inactive(member.concept)

    def text_matches(self, text, member):
        return text.matches(member.provider, member.concept, self.display(member))

    # --- one code ---
    def display(self, member):
        return self.designations_of(member).display_for(self.languages)

    def designations_of(self, member):
        return Designations(member.provider, member.concept, member.vs_concept,
                            self.value_set.data.get('language'))

    def status(self, member):
        """The code's status when it has one other than active; an inactive code always has one."""
        provider, concept = member.provider, member.concept
        status = provider.get_status(concept)
        return status if status and status != 'active' else ('inactive' if provider.is_inactive(concept) else None)

    def extension_properties(self, member):
        """The code's order, label and weight, as properties: the value set's own extensions on it first."""
        own = [ext for ext in (member.vs_concept or {}).get('extension') or [] if isinstance(ext, dict)]
        given = [ext for ext in member.provider.extensions(member.concept) if isinstance(ext, dict)]
        values = []
        for code, standard, kind, urls in EXTENSION_PROPERTIES:
            value = next((item for ext in own + given if ext.get('url') in urls
                          for key, item in ext.items() if key.startswith('value')), None)
            if value is None and code == 'weight':
                value = member.provider.item_weight(member.concept)
            if value is not None:
                values.append({'code': code, kind: value})
                self.declare(code, standard_uri(standard))
        return values

    def declare(self, code, uri):
        if code not in self.declared:
            self.declared[code] = uri

    def property_values(self, member):
        """The code's properties: its order, label and weight, its status, then those asked for."""
        provider, concept = member.provider, member.concept
        values = self.extension_properties(member)
        status = self.status(member)
        if status:
            values.append({'code': 'status', 'valueCode': status})
            self.declare('status', standard_uri('status'))
        if not self.asked_properties:
            return values
        definitions = {item.get('code'): item for item in provider.property_definitions()}
        everything = '*' in self.asked_properties
        wanted = set(definitions) if everything else set(self.asked_properties)
        if 'definition' in self.asked_properties:
            definition = provider.definition(concept)
            if definition:
                values.append({'code': 'definition', 'valueString': definition})
                self.declare('definition', standard_uri('definition'))
        for value in provider.properties(concept):
            code = value.get('code')
            if code not in wanted or code == 'status' and status:
                continue
            definition = definitions.get(code)
            if definition is None and not everything and code not in self.asked_properties:
                continue
            values.append(value)
            self.declare(code, (definition or {}).get('uri'))
        return values

    def names_version(self, member):
        """Whether the member's entry names its version: only when the expansion holds more than one version of its
        code system."""
        return bool(member.version) and len(self.versions.get(member.system, ())) > 1

    def entry(self, member):
        if isinstance(member.provider, StoredCodeSystemProvider):  # as stored $expand lists a stored code system's
            with_designations = self.boolean('includeDesignations') is True
            entry = expansion_entry(with_listed(stored_member(
                member.concept, member.system, member.version, self.stored_language, with_designations),
                member.vs_concept, with_designations, ECHOED_EXTENSIONS))
            if not self.names_version(member):
                entry.pop('version', None)
            return entry
        provider, concept = member.provider, member.concept
        entry = {'system': member.system}
        if self.names_version(member):
            entry['version'] = member.version
        entry['code'] = member.code
        display = self.display(member)
        if display:
            entry['display'] = display
        if provider.is_abstract(concept):
            entry['abstract'] = True
        if provider.is_inactive(concept):
            entry['inactive'] = True
        own = [ext for ext in (member.vs_concept or {}).get('extension') or []
               if isinstance(ext, dict) and ext.get('url') in ECHOED_EXTENSIONS]
        given = [ext for ext in provider.extensions(concept) if isinstance(ext, dict) and ext.get('url') in RENDERING
                 and not any(item.get('url') == ext.get('url') for item in own)]
        extensions = own + given
        if extensions:
            entry['extension'] = extensions
        designations = self.designations(member, display)
        if designations:
            entry['designation'] = designations
        values = self.property_values(member)
        if values:
            entry['property'] = values
        return entry

    @property
    def stored_language(self):
        """The language a stored code system's members are displayed in: the first display language asked, as stored
        $expand reads displayLanguage."""
        return next((str(language.code) for language in getattr(self.languages, 'languages', None) or []
                     if language.code and language.code != '*'), None)

    def designations(self, member, display):
        """
        The code's designations (includeDesignations, or the designation tokens asked for), but the one shown as its
        display: when that isn't the code system's own display, the code system's display is one of them, as the
        preferred one for its language. A designation's language is left out when it only inherits the code system's.
        """
        tokens = self.params.designations
        if not tokens and self.boolean('includeDesignations') is not True:
            return []
        found = self.designations_of(member).all
        own = next((item for item in found if item.is_display), None)
        shown = own if own is not None and own.value == display else \
            next((item for item in found if not item.is_display and item.value == display), None)
        listed = []
        for item in found:
            if item is shown or not item.value or tokens and not any(token_matches(token, item) for token in tokens):
                continue
            entry = {}
            if item.extensions:
                entry['extension'] = list(item.extensions)
            if item.language and (item.is_display or not item.inherited):
                entry['language'] = item.language
            use = DesignationUse.PREFERRED_FOR_LANGUAGE if item.is_display else item.use
            if use:
                entry['use'] = dict(use)
            entry['value'] = item.value
            listed.append(entry)
        return listed

    # --- the shape ---
    def nests(self, member, text_filtered):
        source = member.source
        if not getattr(source, 'hierarchical', False) or \
                getattr(source, 'definition', None) is not self.definition:  # what an import adds is flat
            return False
        return not (text_filtered and source.kind == 'system')

    def contains(self, members, flat, text_filtered):
        """The expansion.contains of the members: nested under their nearest ancestor in the expansion, unless flat."""
        entries = [(member, self.entry(member)) for member in members]
        if flat:
            return [entry for _, entry in entries]
        by_concept = {(member.system, member.version, member.code): entry for member, entry in entries}
        roots, parents = [], {}
        for member, entry in entries:
            parent = self.nearest_ancestor(member, by_concept) if self.nests(member, text_filtered) else None
            if parent is None:
                roots.append(entry)
            else:
                parent.setdefault('contains', []).append(entry)
                parents[id(entry)] = parent
        if any(self.depth(entry, parents) > MAX_NESTING for _, entry in entries):  # too deep to write: flat
            for _, entry in entries:
                entry.pop('contains', None)
            return [entry for _, entry in entries]
        return roots

    @staticmethod
    def depth(entry, parents):
        found = 0
        while id(entry) in parents and found <= MAX_NESTING:
            entry, found = parents[id(entry)], found + 1
        return found

    def nearest_ancestor(self, member, by_concept):
        """The entry of the member's nearest ancestor in the expansion (of the same code system version), if any."""
        provider, seen = member.provider, set()
        pending = list(provider.parents(member.concept))
        while pending:
            self.context.check_time()
            parent = pending.pop(0)
            code = provider.code(parent)
            if code in seen or code == member.code:
                continue
            seen.add(code)
            found = by_concept.get((member.system, member.version, code))
            if found is not None:
                return found
            pending.extend(provider.parents(parent))
        return None

    # --- the parameters ---
    def used(self, members, evaluated):
        used = [{'name': 'used-codesystem', 'valueUri': canonical} for canonical in self.used_code_systems(evaluated)]
        used += [{'name': 'used-valueset', 'valueUri': canonical} for canonical in self.definition.used_value_sets]
        fragments, warnings = [], []
        for provider in (source.provider for source in self.definition.parts() if source.provider):
            canonical = f'{provider.system()}|{provider.version()}' if provider.version() else provider.system()
            if provider.content_mode() == 'fragment' and canonical not in fragments:
                fragments.append(canonical)
        for provider in self.providers(members):
            canonical = f'{provider.system()}|{provider.version()}' if provider.version() else provider.system()
            warnings += [(status, canonical) for status in self.code_system_warnings(provider)]
        warnings += self.value_set_warnings()
        used += [{'name': 'used-supplement', 'valueUri': canonical}
                 for canonical in sorted(used_supplements(self.workspace, self.supplement_entries()))]
        used += [{'name': 'used-fragment', 'valueUri': canonical} for canonical in fragments]
        seen = set()
        for status, canonical in warnings:
            if (status, canonical) not in seen:
                seen.add((status, canonical))
                used.append({'name': f'warning-{status}', 'valueUri': canonical})
        return used, fragments

    def check_supplements(self):
        """
        The supplements it would use, checked once OCL's expansion is built: a carried global one of a code system a
        stored value set it imports holds is refused (refuse_stored_supplements); one the request names, or the value
        set declares, that applies to none of the code system versions its evaluations used (its own and its imports')
        is VALUESET_SUPPLEMENT_MISSING; and each carried value set it imports, with its own declarations
        (check_imports). Nothing is read when no supplement is in play (Workspace.has_supplements).
        """
        if not self.workspace.has_supplements:
            return
        refuse_stored_supplements(self.context, self.definition)
        bases = {base.id: base for base in [*self.expansion.supplement_bases(), *self.workspace.bases_of()]}
        require_applied(self.workspace, list(bases.values()), self.workspace.declaring)
        check_imports(self.workspace, self.definition)

    def built_imports(self, included=False):
        """OCL's expansions of the carried value sets it imports, however deep, as the workspace built them; with
        `included`, of only those whose members are its own: imported by an include, never an exclude, all the way"""
        reached = self.definition.reachable() if not included else self.included_imports()
        for current in reached:
            if isinstance(current, Definition) and current is not self.definition:
                built = self.workspace.built.get(self.workspace.version_loaded(current.resource).id)
                if built is not None:
                    yield built

    def included_imports(self):
        """The value set and those its includes import, however deep, each once, along includes alone"""
        seen, stack = set(), [self.definition]
        while stack:
            current = stack.pop()
            if id(current) not in seen:
                seen.add(id(current))
                yield current
                stack += [imported for part in current.includes for imported in part.imports if imported is not None]

    def supplement_entries(self):
        """What OCL's expansion of the value set, and of each carried value set it imports, recorded it applied
        (Expansion.supplements_used): an import's own declarations select its members too"""
        return [entry for built in (self.expansion, *self.built_imports()) for entry in built.supplements_used or []]

    def used_code_systems(self, evaluated):
        """The code system versions the expansion used: those included, the releases its stored members are reported
        in (`evaluated`: all its members, not only a page's), and those an exclude took codes away by; the versions of
        one code system in version order."""
        found = list(self.definition.used_code_systems)
        listed = set(found)  # `evaluated` can be every member of a large expansion
        for member in evaluated:  # one a stored import adds, or one an include names by its OCL path, isn't listed
            if isinstance(member.provider, StoredCodeSystemProvider):
                canonical = f'{member.system}|{member.version}' if member.version else member.system
                if canonical not in listed:
                    listed.add(canonical)
                    found.append(canonical)
        for source in self.definition.parts():
            resolution = source.resolution
            if source.role == 'exclude' and resolution is not None and resolution.provider is not None:
                canonical = f'{source.system}|{resolution.version}' if resolution.version else source.system
                if canonical not in found:
                    found.append(canonical)
        order = list(dict.fromkeys(canonical.partition('|')[0] for canonical in found))
        by_system = {system: [item for item in found if item.partition('|')[0] == system] for system in order}
        return [item for system in order for item in sorted(by_system[system], key=cmp_to_key(
            lambda left, right: versions.compare(left.partition('|')[2], right.partition('|')[2])))]

    def system_versions(self):
        """The versions of each code system the value set's includes and excludes name (else resolve to)."""
        found = {}
        for source in self.definition.parts():
            if source.system:
                held = found.setdefault(source.system, set())
                resolved = source.resolution.version if source.resolution is not None else None
                stated = None if versions.is_wildcard(source.version_stated) else source.version_stated
                if stated or resolved:
                    held.add(stated or resolved)
        return found

    @staticmethod
    def providers(members):
        found = {}
        for member in members:
            if member.provider is not None:
                found.setdefault((member.system, member.version), member.provider)
        return list(found.values())

    @staticmethod
    def code_system_warnings(provider):
        status = provider.status() or {}
        found = []
        if status.get('status') == 'draft':
            found.append('draft')
        if status.get('experimental'):
            found.append('experimental')
        if status.get('standards_status') in ('deprecated', 'withdrawn'):
            found.append(status['standards_status'])
        return found

    def value_set_warnings(self):
        """warning-deprecated / warning-withdrawn for the value set and those it imports that say so."""
        return [(info.standards_status, f'{info.url}|{info.version}' if info.version else info.url)
                for info in self.definition.value_sets
                if info.standards_status in ('deprecated', 'withdrawn') and info.url]

    def echoed(self):
        """
        The inputs that shape the expansion, as expansion.parameter repeats them (booleans and numbers typed as they
        are); the display language, wherever it came from; the value set's own expansion parameters; and the version
        rules and default-valueset-version when they decided a version the expansion used.
        """
        echoed, names = [], set()
        for name, value in self.params.given():
            if name not in ECHOED_INPUTS:
                continue
            kind = ECHOED_INPUTS[name]
            if kind == 'valueBoolean':
                value = flag(value)
            elif kind == 'valueInteger':
                value = self.parameters.whole_number(name)
            if value is None or value == '':
                continue
            echoed.append({'name': name, kind: value})
            names.add(name)
        language = self.display_language()
        if language and 'displayLanguage' not in names:
            echoed.append({'name': 'displayLanguage', 'valueCode': language})
            names.add('displayLanguage')
        if self.versions_matched() and 'versionsMatch' not in names:
            echoed.append({'name': 'versionsMatch', 'valueBoolean': True})
            names.add('versionsMatch')
        for name, value in self.own_parameters:
            if name in names or value is None or name == 'versionsMatch':
                continue
            as_flag = flag(value)
            if as_flag is False:
                continue
            echoed.append({'name': name, 'valueBoolean': as_flag} if as_flag is not None else
                          {'name': name, 'valueString': str(value)})
            names.add(name)
        for name, canonical in self.definition.version_rules_used:
            echoed.append({'name': name, 'valueUri': canonical})
        return echoed

    def versions_matched(self):
        """Whether codes were matched across the versions of their code system: versionsMatch true, or by default
        an exclude of all of one version taking codes from another version the value set includes."""
        stated = getattr(self.definition, 'versions_match', None)
        if stated is not None:
            return stated == 'true'
        included = {(source.system, source.resolution.version) for source in self.definition.includes
                    if source.system and source.resolution is not None}
        return any(source.kind == 'system' and source.version_stated and any(
            system == source.system and version != source.version_stated for system, version in included)
            for source in self.definition.excludes)

    def display_language(self):
        """The display language when the request didn't give one: the value set's own, else Accept-Language, else
        the value set's language."""
        data = self.value_set.data
        for text in (self.own('displayLanguage'), self.params.headers.get('Accept-Language'), data.get('language')):
            if isinstance(text, str) and text:
                return text
        return None

    # --- the answer ---
    def page(self, members, complete):
        offset, count, limit = self.params.offset or 0, self.params.count, self.context.expansion_limit
        if count is None or count == 0 and not complete:  # count=0 asks for the total alone
            if len(members) - offset > limit:  # the walk stops one past the limit
                url = self.value_set.url or self.value_set.data.get('id') or 'the value set'
                raise messages.issue('error', 'too-costly', 'too-costly', 'VALUESET_TOO_COSTLY', value_set=url,
                                     limit=limit)
            return members[offset:]
        return members[offset:offset + min(count, limit)]

    def answer(self):
        self.evaluated()  # a filter OCL can't apply is the definition's error, before what it would use is checked
        self.raise_errors()
        self.check_code_systems()
        members, text_filtered, complete = self.members()
        self.versions = self.system_versions()
        for member in self.built:  # a stored import's members name their own (all of them, not only those read)
            if member.system not in self.versions or member.source is None or not member.source.system:
                self.versions.setdefault(member.system, set()).add(member.version)
        paged = self.params.count is not None or self.params.offset is not None
        returned = self.page(members, complete)
        flat = paged or self.boolean('excludeNested') is True or bool(self.definition.excludes)
        contains = self.contains(returned, flat, text_filtered)
        used, fragments = self.used(members, self.built)
        expansion = {}
        extensions = self.unclosed(fragments)
        if extensions:
            expansion['extension'] = extensions
        expansion.update({'identifier': f'urn:uuid:{uuid.uuid4()}', 'timestamp': now_instant()})
        if complete:
            expansion['total'] = len(members)
        if self.params.offset is not None:
            expansion['offset'] = self.params.offset
        expansion['parameter'] = self.echoed() + used
        if self.declared:
            expansion['property'] = [{'code': code, **({'uri': uri} if uri else {})}
                                     for code, uri in self.declared.items()]
        if contains:
            expansion['contains'] = contains
        data = self.value_set.data
        result = {'resourceType': 'ValueSet', **{key: data[key] for key in METADATA if key in data}}
        if self.boolean('includeDefinition') is True:
            result.update({key: data[key] for key in ('extension', 'contained', 'compose') if data.get(key)})
        result['expansion'] = expansion
        return result

    def unclosed(self, fragments):
        """valueset-unclosed, with the reason: a fragment taken from, every code of a reserved code space a member
        (OCL's expansion has_unlisted_members), or an include that can't list its codes"""
        reserved = list(dict.fromkeys(  # its own, and those of the value sets it imports, whose members it holds
            f"{entry.get('url')}|{entry.get('version')}" if entry.get('version') else entry.get('url')
            for built in (self.expansion, *self.built_imports(included=True)) if built.has_unlisted_members
            for entry in built.reserved_codes or [] if entry.get('all')))
        if self.definition.closed and not fragments and not reserved:
            return []
        if fragments:
            reason = messages.text('expand_unclosed_fragment', systems=fragments)
        elif reserved:
            reason = messages.text('expand_unclosed_reserved', systems=reserved)
        else:
            reason = messages.text('expand_unclosed')
        return [{'url': UNCLOSED, 'valueBoolean': True}, {'url': UNCLOSED_REASON, 'valueString': reason}]


def expand(parameters, context):
    """The expanded value set, R5-shaped; a StoredRepository for a url naming a value set OCL stores. The request's
    workspace is open while it's expanded and written."""
    with request_workspace(context, parameters, context.stored.resolver) as workspace:
        value_set = target_value_set(parameters, context, workspace)
        if isinstance(value_set, StoredRepository):
            return value_set
        if not value_set.data.get('compose') and value_set.data.get('expansion'):
            raise messages.issue('error', 'not-supported', 'not-supported', 'expand_no_definition',
                                 value_set=value_set.url or 'the valueSet input')
        workspace.declaring = workspace.version_loaded(value_set)  # its declared supplements apply to its codes
        return Expansion(parameters, context, value_set, workspace).answer()
