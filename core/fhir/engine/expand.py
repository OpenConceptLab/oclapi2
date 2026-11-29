"""
ValueSet $expand of a value set the request carries (tx-resource, or the valueSet input), as the HL7 Terminology
Ecosystem IG sets it out (requirements.md, $expand). The answer is an R5-shaped ValueSet; core.fhir.engine.r4 writes
it as R4. A url naming a value set OCL stores, which the request doesn't carry, is the stored path's: it is handed back
(StoredRepository) before anything is expanded.

- The members are the value set's definition (core.fhir.engine.valuesets: includes, excludes, imports, versionsMatch
  and the version rules), then the request's own narrowing: activeOnly drops inactive codes, excludeNotForUI abstract
  ones; filter keeps the codes whose display or a designation, in the language searched, has a word starting with each
  word of the filter (the language searched: the first display language asked for that the code system has, else its
  own).
- What can't be expanded fails: a code system (or version) an include or exclude names that the request can't resolve
  (UNKNOWN_CODESYSTEM_VERSION_EXP when other versions are known), one check-system-version disagrees with
  (VALUESET_VERSION_CHECK), an import that can't be found (VS_EXP_IMPORT_UNK_PINNED when default-valueset-version
  named it), and a supplement the request or a value set would use, which isn't supported.
- The size: count / offset page the members; with no count, more than the expansion limit (FHIR_TX_EXPANSION_LIMIT, or
  a lower X-TOO-COSTLY-THRESHOLD) is too costly (VALUESET_TOO_COSTLY), and a page holds at most that many. The members
  are read no further than one past that limit after the offset; total is given when every member was read.
- The hierarchy: members of an include of a whole code system (without a text filter) or of a hierarchy filter (is-a,
  descendent-of, child-of) nest under their nearest ancestor in the expansion, as the code system states its
  hierarchy; others (those an imported value set adds among them), and every member when excludeNested is true, the
  expansion is paged or the value set excludes anything, are flat.
- Each code: system, version (when the value set names more than one version of its system), code, display (the best
  one for the display languages; none when none fits a language asked for without a fallback), abstract (not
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
- The value set's metadata is repeated, its definition (compose, contained) only with includeDefinition.
- An expansion that is knowingly incomplete (a fragment, a set of codes that can't be listed) is marked unclosed, with
  the reason.
"""
import datetime
import re
import uuid
from functools import cmp_to_key

from core.fhir.engine import messages
from core.fhir.engine.api import CONCEPT_PROPERTIES
from core.fhir.engine.context import StoredRepository
from core.fhir.engine import versions
from core.fhir.engine.designations import Designations, DesignationUse, token_matches
from core.fhir.engine.params import value_set_parameters
from core.fhir.engine.valuesets import ValueSetCompose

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
# The value set's metadata the expansion repeats (its definition, narrative and extensions are left out)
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


def target_value_set(parameters, context):
    """The value set to expand: the valueSet input, else the one url (and valueSetVersion) names; or the
    StoredRepository the stored path answers for."""
    inline = context.resources.inline_value_set
    if inline is not None:
        return inline
    url, _, piped = (parameters.text('url') or '').partition('|')
    if not url:
        raise messages.issue('error', 'required', 'invalid-data', 'expand_no_value_set', expression='url',
                             http_status=400)
    version = parameters.text('valueSetVersion') or piped or None
    found = context.value_set(url, version)
    if found is None:
        raise messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_', expression='url',
                             http_status=404, value_set=f'{url}|{version}' if version else url)
    return found


def flag(value):
    """An expansion parameter's value as a boolean, whatever type it came as; None when it isn't one."""
    if isinstance(value, bool):
        return value
    return {'true': True, 'false': False}.get(str(value).strip().lower()) if value is not None else None


def words(text):
    return [word.lower() for word in WORD.findall(text or '')]


def composes(compose):
    """A carried value set's compose and those of the carried value sets it imports, however deep, each once however
    many routes reach it (a stored import's are the stored path's)."""
    pending, seen = [compose], set()
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending += [item for item in current.imported if isinstance(item, ValueSetCompose)]


def sources(compose):
    """Every include and exclude of a carried value set's compose and of those it imports, each once (composes)."""
    for current in composes(compose):
        yield from current.includes
        yield from current.excludes


def canonical_of(source):
    """An include's (or exclude's) code system as a canonical, with the version it resolved to when it did."""
    version = source.resolution.version if source.resolution is not None else None
    return f'{source.system}|{version}' if version else source.system


def refuse_supplements(context, compose):
    """A supplement a carried value set, or one it imports, would use is refused (context.refuse_supplements); for a
    stored import, a global one of a code system its stored expansion holds. Each value set is checked once, within
    the request's time."""
    for current in compose.reachable():
        context.check_time()
        if isinstance(current, ValueSetCompose):
            context.refuse_supplements(current.resource, [canonical_of(source) for source in [*current.includes,
                                                                                              *current.excludes]
                                                          if source.system])
        else:
            context.refuse_stored_supplements(current.provider)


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

    def __init__(self, parameters, context, value_set):
        self.parameters, self.context, self.value_set = parameters, context, value_set
        self.params = context.params
        self.own_parameters = value_set_parameters(value_set)
        self.languages = self.params.working_languages(value_set)
        self.compose = ValueSetCompose(context, value_set)
        self.asked_properties = self.properties_asked()
        self.declared = {}  # property code -> its uri (None when it has none), in the order first returned
        self.versions = {}  # system -> the versions of it the expansion holds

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
        kept, seen, complete = [], set(), True
        for member in self.compose.walk():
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
        self.raise_errors()
        self.check_code_systems()
        # a paged expansion keeps the walk's order, so its pages don't depend on where each starts
        paged = self.params.count is not None or self.params.offset is not None
        return (kept if paged else self.same_codes_together(kept)), bool(text.words), complete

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
        missing = self.compose.missing_imports  # its own and its imports', however deep
        errors = [messages.issue('error', 'not-found', 'not-found', 'VS_EXP_IMPORT_UNK_PINNED', value_set=url,
                                 version=version) if pinned else
                  messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_',
                                 value_set=f'{url}|{version}' if version else url)
                  for url, version, pinned in missing]
        errors += [issue for issue in self.compose.issues if issue.severity in ('error', 'fatal')
                   and not (missing and issue.message_id == 'Unable_to_resolve_value_Set_')]
        if errors:
            first = errors[0]
            first.extra = [*first.extra, *errors[1:]]
            raise first

    def check_code_systems(self):
        """A code system the value set (or one it imports) includes or excludes that can't be used fails the expansion:
        unknown, a version it doesn't have (UNKNOWN_CODESYSTEM_VERSION_EXP), one check-system-version disagrees with
        (VALUESET_VERSION_CHECK), a supplement, or content not present."""
        for source in sources(self.compose):
            resolution = source.resolution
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
        if member.provider is None:  # a stored import's member: its expansion entry says
            return bool((member.vs_concept or {}).get('abstract'))
        return member.provider.is_abstract(member.concept)

    @staticmethod
    def is_inactive(member):
        if member.provider is None:  # a stored import's member: its expansion entry says
            return bool((member.vs_concept or {}).get('inactive'))
        return member.provider.is_inactive(member.concept)

    def text_matches(self, text, member):
        if member.provider is None:
            entry = member.vs_concept or {}
            held = [words(entry.get('display'))] + [words(item.get('value')) for item in entry.get('designation') or []]
            return all(any(word.startswith(wanted) for found in held for word in found) for wanted in text.words)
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

    def entry(self, member):
        if member.provider is None:  # a stored import's member: its expansion entry, as the stored path made it
            listed = self.params.designations or self.boolean('includeDesignations') is True  # (read to filter too)
            return {key: value for key, value in (member.vs_concept or {}).items()
                    if key != 'contains' and (key != 'designation' or listed)}
        provider, concept = member.provider, member.concept
        entry = {'system': member.system}
        if member.version and len(self.versions.get(member.system, ())) > 1:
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
        if member.provider is None or not getattr(source, 'hierarchical', False) or \
                getattr(source, 'compose', None) is not self.compose:  # what an import adds is flat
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
    def used(self, members):
        used = [{'name': 'used-codesystem', 'valueUri': canonical} for canonical in self.used_code_systems()]
        used += [{'name': 'used-valueset', 'valueUri': canonical} for canonical in self.compose.used_value_sets]
        fragments, warnings = [], []
        for provider in (source.provider for source in sources(self.compose) if source.provider):
            canonical = f'{provider.system()}|{provider.version()}' if provider.version() else provider.system()
            if provider.content_mode() == 'fragment' and canonical not in fragments:
                fragments.append(canonical)
        for provider in self.providers(members):
            canonical = f'{provider.system()}|{provider.version()}' if provider.version() else provider.system()
            warnings += [(status, canonical) for status in self.code_system_warnings(provider)]
        warnings += self.value_set_warnings()
        used += [{'name': 'used-fragment', 'valueUri': canonical} for canonical in fragments]
        seen = set()
        for status, canonical in warnings:
            if (status, canonical) not in seen:
                seen.add((status, canonical))
                used.append({'name': f'warning-{status}', 'valueUri': canonical})
        return used, fragments

    def used_code_systems(self):
        """The code system versions the expansion used: those included, and those an exclude took codes away by;
        the versions of one code system in version order."""
        found = list(self.compose.used_code_systems)
        for source in sources(self.compose):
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
        for source in sources(self.compose):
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
                for info in self.compose.value_sets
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
        for name, canonical in self.compose.version_rules_used:
            echoed.append({'name': name, 'valueUri': canonical})
        return echoed

    def versions_matched(self):
        """Whether codes were matched across the versions of their code system: versionsMatch true, or by default
        an exclude of all of one version taking codes from another version the value set includes."""
        stated = getattr(self.compose, 'versions_match', None)
        if stated is not None:
            return stated == 'true'
        included = {(source.system, source.resolution.version) for source in self.compose.includes
                    if source.system and source.resolution is not None}
        return any(source.kind == 'system' and source.version_stated and any(
            system == source.system and version != source.version_stated for system, version in included)
            for source in self.compose.excludes)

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
        refuse_supplements(self.context, self.compose)
        members, text_filtered, complete = self.members()
        self.versions = self.system_versions()
        for member in members:  # a stored import's members name their own
            if member.system not in self.versions or member.provider is None:
                self.versions.setdefault(member.system, set()).add(member.version)
        paged = self.params.count is not None or self.params.offset is not None
        returned = self.page(members, complete)
        flat = paged or self.boolean('excludeNested') is True or bool(self.compose.excludes)
        contains = self.contains(returned, flat, text_filtered)
        used, fragments = self.used(members)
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
            result.update({key: data[key] for key in ('contained', 'compose') if data.get(key)})
        result['expansion'] = expansion
        return result

    def unclosed(self, fragments):
        if self.compose.closed and not fragments:
            return []
        reason = messages.text('expand_unclosed_fragment', systems=fragments) if fragments else \
            messages.text('expand_unclosed')
        return [{'url': UNCLOSED, 'valueBoolean': True}, {'url': UNCLOSED_REASON, 'valueString': reason}]


def expand(parameters, context):
    """The expanded value set, R5-shaped; a StoredRepository for a url naming a value set OCL stores."""
    value_set = target_value_set(parameters, context)
    if isinstance(value_set, StoredRepository):
        return value_set
    if not value_set.data.get('compose') and value_set.data.get('expansion'):
        raise messages.issue('error', 'not-supported', 'not-supported', 'expand_no_definition',
                             value_set=value_set.url or 'the valueSet input')
    return Expansion(parameters, context, value_set).answer()
