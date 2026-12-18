"""
A code system with the supplements that apply to it (core.sources.supplements) and the codes of its reserved code
spaces (core.sources.reserved_codes), as the FHIR layer presents OCL's merged concept: what the code system says of a
concept, then what each supplement in use adds, in the order they apply (ExpansionEvaluation.supplements_for: named,
declared, then by default).

Which supplements apply, and the names, definitions and properties each adds to a concept, are OCL's merge
(ExpansionEvaluation.merged). A supplement the request carries also gives, from its resource beside the version it's
loaded as, what OCL's model doesn't hold: a designation's use and extensions, typed property values, and the concept's
extensions (itemWeight, codesystem-label, rendering-*), as a carried code system does (core.fhir.engine.codesystem).

- Designations: the code system's own, then each supplement's names (its display among them), each once, with its
  source (the supplement's url|version). A name with no language (core.concepts.constants.ANY_LANGUAGE) has none, so
  it fits any language asked for; a supplement's language is stated on each of its names.
- The display: with no languages, the code system's own; else the best for the languages among them all, the code
  system's own first in each language (core.fhir.engine.designations), so a supplement's stays a valid display beside
  it.
- The definition, an extension and the item weight: the code system's own, else the first supplement's.
- Properties: the code system's own values, then each supplement's; declared as each declares them.
- A code in a reserved code space that no concept defines (reserved(): a ReservedConcept) is a code of the code system:
  its names are those of the extension-codes supplement in use that defines it (OCL's core finds it: reserved_codes
  .locate), else its space's default display alone. A display given for it is checked as strictly as its definition
  allows (display_rule): one a global supplement gives is the code system's own; one a supplement gives only when
  named or declared is one correct display among others (another is a warning); a default display is a placeholder,
  so any display is valid.
"""
from core.common.fhir_helpers import bcp47
from core.concepts.models import in_order
from core.fhir.engine import api, messages
from core.fhir.engine.designations import Designations
from core.fhir.properties import typed_values
from core.sources.models import Source
from core.sources.supplements import SupplementNotFound

INACTIVE_NAME = 'inactive'  # a retired name's status
# how strictly a display given for a concept is checked (SupplementedCodeSystem.display_rule)
DISPLAY_WARNS, DISPLAY_ANY = 'warning', 'any'


class ReservedConcept:  # pylint: disable=too-few-public-methods
    """The handle of a code in a reserved code space that no concept defines: its core.sources.reserved_codes
    .ReservedCode (the code, the space, and the extension-codes supplement concept that defines it, if any)."""
    __slots__ = ('reserved',)

    def __init__(self, reserved):
        self.reserved = reserved

    @property
    def code(self):
        return self.reserved.code


class SupplementedCodeSystem(api.CodeSystemProvider):  # pylint: disable=too-many-public-methods
    """A code system provider (`base`) with the supplements that apply to it (`uses`, SupplementUses in order), and
    the codes of its reserved code spaces."""

    def __init__(self, base, uses, merged_of, carried_of, reserved_of=None):  # pylint: disable=too-many-arguments
        """merged_of(concept): the concept's MergedConcept (core.sources.supplements), or None; carried_of(use): the
        provider of a supplement's carried resource (core.fhir.engine.codesystem.InMemoryCodeSystem), None when OCL
        stores it; reserved_of(code): the code's ReservedCode in the version's reserved code spaces, or None."""
        self.base, self.uses = base, list(uses)
        self.merged_of, self.carried_of, self.reserved_of = merged_of, carried_of, reserved_of

    def __getattr__(self, name):
        """What callers read of the code system's own provider beyond the interface (its nodes, say)."""
        if name == 'base':
            raise AttributeError(name)
        return getattr(self.base, name)

    # --- the supplements ---
    def source_of(self, use):
        """A supplement's canonical, as its designations and used-supplement name it: url|version"""
        carried = self.carried_of(use)
        version = carried.version() if carried is not None else use.label
        return f'{use.url}|{version}' if version else use.url

    def supplements(self):
        return list(dict.fromkeys(self.source_of(use) for use in self.uses))

    def carried_node(self, use, code):
        """(the provider of a supplement the request carries, its concept with the code), or (None, None): the code
        as written, else ignoring case when the code system isn't case-sensitive, as OCL's merge matches them."""
        carried = self.carried_of(use) if use is not None else None
        if carried is None or not isinstance(code, str):
            return None, None
        found = carried.by_code.get(code)
        if found is None and not self.base.is_case_sensitive():
            found = carried.by_folded.get(code.casefold())
        return (carried, found) if found is not None else (None, None)

    def items(self, concept, kind):
        """[(use, [item])]: each supplement's merged names, descriptions or extras for the concept, in order"""
        merged = self.merged_of(concept)
        found = getattr(merged, kind, None) or []
        return [(use, [item.item for item in found if item.use is not None and item.use.version.id == use.version.id])
                for use in self.uses]

    def named(self, use, code, names):
        """A supplement's names (ConceptName rows) for a code as designations, each once, with their source; enriched
        from the supplement's resource when the request carries it."""
        carried, node = self.carried_node(use, code)
        given = list(carried.designations(node)) if node is not None else []
        source, found = self.source_of(use), []
        for name in names:
            language = bcp47(name.locale) or None  # none (ANY_LANGUAGE): any language
            match = next((entry for entry in given if entry.value == name.name and
                          (entry.language or '') == (name.locale or '')), None)
            if match is not None:
                given.remove(match)
                found.append(match._replace(is_display=False, language=language, inherited=False, source=source))
            else:
                found.append(api.Designation(False, INACTIVE_NAME if name.retired else 'active', language, None,
                                             name.name, [], False, source))
        return found

    def supplement_designations(self, concept):
        """Each supplement's names for the concept (OCL's merge) as designations"""
        code = self.base.code(concept)
        return [designation for use, names in self.items(concept, 'names')
                for designation in self.named(use, code, names)]

    # --- reserved code spaces ---
    def reserved(self, code):
        """A code in a reserved code space that no concept defines, as a ReservedConcept; None for any other (the
        caller has found no concept with the code)."""
        found = self.reserved_of(code) if self.reserved_of is not None and isinstance(code, str) and code and \
            '\x00' not in code else None  # (no code has a NUL)
        return ReservedConcept(found) if found is not None else None

    @staticmethod
    def preferred_name(definition):
        """An extension-codes supplement concept's display: its first preferred name, else its first name"""
        names = [name for name in in_order(definition.names) if name.name and not name.retired]
        return next((name.name for name in names if name.locale_preferred), names[0].name if names else None)

    def reserved_designations(self, concept):
        reserved = concept.reserved
        if reserved.definition is None:  # its space's default display, in the code system's language
            language = self.base.default_language()
            return [api.Designation(True, 'active', language, None, reserved.default_display, [], False)]
        display = self.preferred_name(reserved.definition)
        found = self.named(reserved.use, reserved.code, in_order(reserved.definition.names))
        shown = next((item for item in found if item.value == display), None)
        return [item._replace(is_display=True) if item is shown else item for item in found]

    def display_rule(self, concept):
        """How strictly a display given for the concept is checked: None, as the code system's own; DISPLAY_WARNS for
        a reserved code an extension-codes supplement defines only when named or declared (another display is a
        warning); DISPLAY_ANY for one with only its space's default display, a placeholder (any display is valid)."""
        if not isinstance(concept, ReservedConcept):
            return None
        reserved = concept.reserved
        if reserved.definition is None:
            return DISPLAY_ANY
        return None if reserved.use.version.supplement_global else DISPLAY_WARNS

    # --- the code system ---
    def system(self):
        return self.base.system()

    def version(self):
        return self.base.version()

    def name(self):
        return self.base.name()

    def title(self):
        return self.base.title()

    def status(self):
        return self.base.status()

    def content_mode(self):
        return self.base.content_mode()

    def default_language(self):
        return self.base.default_language()

    def is_case_sensitive(self):
        return self.base.is_case_sensitive()

    def version_algorithm(self):
        return self.base.version_algorithm()

    def version_needed(self):
        return self.base.version_needed()

    def value_set(self):
        return self.base.value_set()

    def has_parents(self):
        return self.base.has_parents()

    def total_count(self):
        return self.base.total_count()

    def property_definitions(self):
        """The code system's own, then each supplement's that the code system doesn't declare"""
        found = list(self.base.property_definitions())
        known = {item.get('code') for item in found}
        for use in self.uses:
            carried = self.carried_of(use)
            declared = carried.property_definitions() if carried is not None else [
                {key: item.get(key) for key in ('code', 'uri', 'type', 'description')}
                for item in use.version.properties or [] if isinstance(item, dict)]
            for item in declared:
                if item.get('code') not in known:
                    known.add(item.get('code'))
                    found.append(item)
        return found

    # --- its concepts ---
    def locate(self, code):
        return self.base.locate(code)

    def code(self, concept):
        return concept.code if isinstance(concept, ReservedConcept) else self.base.code(concept)

    def display(self, concept, languages=None):
        if languages is not None:
            return Designations(self, concept).display_for(languages)
        if isinstance(concept, ReservedConcept):
            definition = concept.reserved.definition
            return self.preferred_name(definition) if definition is not None else concept.reserved.default_display
        return self.base.display(concept)

    def definition(self, concept):
        if isinstance(concept, ReservedConcept):
            definition = concept.reserved.definition
            described = [(concept.reserved.use, in_order(definition.descriptions))] if definition is not None else []
        else:
            own = self.base.definition(concept)
            if own:
                return own
            described = self.items(concept, 'descriptions')
        for _, descriptions in described:
            found = next((item.name for item in descriptions if item.name and not item.retired), None)
            if found:
                return found
        return None

    def is_abstract(self, concept):
        return not isinstance(concept, ReservedConcept) and self.base.is_abstract(concept)

    def is_inactive(self, concept):
        return not isinstance(concept, ReservedConcept) and self.base.is_inactive(concept)

    def is_deprecated(self, concept):
        return not isinstance(concept, ReservedConcept) and self.base.is_deprecated(concept)

    def get_status(self, concept):
        return None if isinstance(concept, ReservedConcept) else self.base.get_status(concept)

    def designations(self, concept):
        if isinstance(concept, ReservedConcept):
            return self.reserved_designations(concept)
        return list(self.base.designations(concept)) + self.supplement_designations(concept)

    def sources(self, concept):
        """[(use, the supplement's carried provider, its concept)] of each supplement in use whose resource has the
        concept; for a reserved code, of the one that defines it"""
        if isinstance(concept, ReservedConcept):
            uses = [concept.reserved.use] if concept.reserved.definition is not None else []
        else:
            uses = self.uses
        code = self.code(concept)
        return [(use, *self.carried_node(use, code)) for use in uses]

    def properties(self, concept):
        """The code system's own values, then each supplement's: as its resource types them when carried, else as
        its version declares them"""
        if isinstance(concept, ReservedConcept):
            return [value for _, carried, node in self.sources(concept) if node is not None
                    for value in carried.properties(node)]
        found = list(self.base.properties(concept))
        for use, extras in self.items(concept, 'extras'):
            carried, node = self.carried_node(use, self.base.code(concept))
            if node is not None:
                found += carried.properties(node)
                continue
            types = {item.get('code'): item.get('type') for item in use.version.properties or []
                     if isinstance(item, dict)}
            for code, value in extras:
                found += typed_values(code, types.get(code), value)
        return found

    def extensions(self, concept):
        """The code system's own, then each extension of a supplement it carries whose url the concept has none of"""
        found = [] if isinstance(concept, ReservedConcept) else list(self.base.extensions(concept))
        for _, carried, node in self.sources(concept):
            if node is not None:
                held = {item.get('url') for item in found if isinstance(item, dict)}
                found += [item for item in carried.extensions(node)
                          if isinstance(item, dict) and item.get('url') not in held]
        return found

    def item_weight(self, concept):
        own = None if isinstance(concept, ReservedConcept) else self.base.item_weight(concept)
        if own is not None:
            return own
        for _, carried, node in self.sources(concept):
            weight = carried.item_weight(node) if node is not None else None
            if weight is not None:
                return weight
        return None

    # --- the hierarchy: the code system's own (a supplement adds none; a reserved code has none) ---
    def roots(self):
        return self.base.roots()

    def children(self, concept):
        return [] if isinstance(concept, ReservedConcept) else self.base.children(concept)

    def parents(self, concept):
        return [] if isinstance(concept, ReservedConcept) else self.base.parents(concept)

    def subsumes(self, ancestor, concept):
        if isinstance(ancestor, ReservedConcept) or isinstance(concept, ReservedConcept):
            return self.code(ancestor) == self.code(concept)
        return self.base.subsumes(ancestor, concept)

    def iterate_all(self):
        return self.base.iterate_all()


def require_applied(workspace, bases, collection_version=None, named=True):
    """
    VALUESET_SUPPLEMENT_MISSING for the first supplement the request names (useSupplement; not with `named` False),
    then that the value set answered for declares (valueset-supplement, `collection_version`), that applies to none of
    the code system versions it used (`bases`; ExpansionEvaluation.require_applied): one unknown, one that isn't a
    supplement, one hidden from the caller and one pinned to other versions all read the same
    (OpenConceptLab/ocl_issues#3033 D9).
    """
    try:
        workspace.evaluation.require_applied(bases, collection_version, named=named)
    except SupplementNotFound as error:
        raise messages.issue('error', 'not-found', 'not-found', 'VALUESET_SUPPLEMENT_MISSING',
                             supplement=error.url) from error


def not_supported(uses, system):
    """The refusal of supplements (SupplementUses) that would apply to a code system OCL stores, which OCL doesn't
    present supplemented yet: never ignored"""
    canonical = f'{uses[0].url}|{uses[0].label}' if uses[0].label else uses[0].url
    return messages.issue('error', 'not-supported', 'not-supported', 'supplement_not_supported', supplement=canonical,
                          system=system)


def refuse_on_stored(workspace, version, collection_version=None, system=None):
    """Refuse the supplements that would apply to a code system version OCL stores (not one the request carries), as
    `collection_version` (else the value set answered for) and the request have them"""
    if version is None or workspace.carried_resource(version) is not None:
        return
    uses = workspace.evaluation.supplements_for(
        version, workspace.declaring if collection_version is None else collection_version)
    if uses:
        raise not_supported(uses, system or version.canonical_url)


def definition_bases(definition):
    """The code system versions a carried value set's definition reaches: those its includes and excludes, and those of
    the value sets it imports, resolve to"""
    found = {}
    for part in definition.parts():
        version = getattr(part.resolution, 'source_version', None) if part.resolution is not None else None
        if version is not None:
            found.setdefault(version.id, version)
    return list(found.values())


def check_imports(workspace, definition, bases_of=None):
    """
    Each carried value set a definition reaches, with its own declared supplements (and the request's), when any
    supplement is in play (Workspace.has_supplements): over the code system versions its own evaluations used
    (Workspace.bases_of), else, for one never evaluated itself (its members came through what it imports, or it wasn't
    needed), over every version its definition reaches (definition_bases), or `bases_of(definition)` when given: one
    that would apply to a code system OCL stores there is refused (refuse_on_stored); one an imported value set
    declares that applies to none of them is VALUESET_SUPPLEMENT_MISSING.
    """
    if not workspace.has_supplements:
        return
    for current in definition.reachable():
        if getattr(current, 'resource', None) is not None:  # a stored import is refused apart
            check_import(workspace, current, current is not definition, bases_of or (lambda reached: bases_or_reach(
                workspace, reached)))


def bases_or_reach(workspace, definition):
    """The code system versions a carried value set's own evaluations used; else, never evaluated itself, every one its
    definition reaches, and those the evaluations of the value sets it reaches used (an import evaluated at a coding's
    own version, say)"""
    found = workspace.bases_of(workspace.version_loaded(definition.resource))
    if found is not None:
        return found
    reach = {base.id: base for base in definition_bases(definition)}
    for current in definition.reachable():
        if getattr(current, 'resource', None) is not None:
            evaluated = workspace.bases_of(workspace.version_loaded(current.resource)) or []
            reach.update((base.id, base) for base in evaluated)
    return list(reach.values())


def check_import(workspace, definition, imported, bases_of):
    """check_imports for one carried value set (`imported`: one the value set answered for imports)"""
    version = workspace.version_loaded(definition.resource)
    bases = bases_of(definition)
    for base in bases:
        refuse_on_stored(workspace, base, version)
    if imported:
        require_applied(workspace, bases, version, named=False)


def used_supplements(workspace, entries):
    """The canonicals (url|version) of the supplements an expansion records it used (Expansion.supplements_used), each
    once, in order: a carried one by its resource's own version"""
    versions = {version.id: version for version in Source.objects.filter(
        id__in={entry.get('id') for entry in entries or []})}
    found = []
    for entry in entries or []:
        version = versions.get(entry.get('id'))
        resource = workspace.carried_resource(version) if version is not None else None
        label = resource.version if resource is not None else entry.get('version')
        canonical = f"{entry.get('url')}|{label}" if label else entry.get('url')
        if entry.get('url') and canonical not in found:
            found.append(canonical)
    return found
