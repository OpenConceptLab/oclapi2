"""
ConceptMap $translate with the ConceptMaps a request carries (tx-resource), as the HL7 Terminology Ecosystem IG sets
it out (requirements.md, $translate) and its translate suites test it. The answer is version-neutral (R5's names);
as_r4() writes it with R4's.

- The concept: sourceCode + sourceSystem (R4: code + system), sourceCoding (coding) or sourceCodeableConcept
  (codeableConcept, each coding in turn). In reverse (R4's reverse, or a targetCode / targetcode, targetCoding or
  targetCodeableConcept) the concept is on the maps' target side, and the system asked for (R4: targetsystem with
  reverse, else system) is on their source side.
- The maps: the one `url` names (url|version, or with conceptMapVersion), else every ConceptMap the request carries,
  in the order it carries them. A url naming a ConceptMap OCL stores, and none the request carries, is the stored
  path's: it is handed back (StoredRepository) before anything else is read. So is a request with no url about codes
  of code systems OCL stores that no carried map has a group for: OCL's own mappings answer it.
- A map applies to a concept within its scope: its sourceScope (in reverse, its targetScope), a value set, when it
  declares one; a concept the value set leaves out is not the map's business, whether the map was named or not, and
  its unmapped doesn't fire. A value set OCL stores is read through its stored expansion. A concept whose membership
  can't be settled (an unknown code system) is let through. A
  request's own sourceScope / targetScope (R4: source / target) narrows the same way: the source concepts must be in
  the one, the target concepts in the other, whichever way the request reads the maps.
- A group applies when its source (in reverse, its target) is the concept's system, in the concept's version when both
  state one, and with a target system named, its other side is that system. A code is compared with the map's as its
  code system compares codes (ignoring case when it isn't case-sensitive). Its elements for the code give the
  matches, each with its relationship (R4's equivalence read as R5's relationship), its target concept, the source
  concept, the map entered (originMap, url|version), and the element's and target's comments, and the target's OCL
  map type when it carries OCL's map-type extension (MAP_TYPE_EXTENSION), as a stored map's matches do; an element
  that says it has no mapping (noMap; R4: a target whose equivalence is unmatched, or with neither a code nor an
  equivalence) gives a match with noMap, the unmatched target's comment and no concept. With no element for the code,
  the group's unmapped answers: fixed (its code), use-source-code (R4: provided; the code itself) or other-map (the
  translation delegated to that map, whose matches stay the entering map's; used-conceptmap names it).
- A match's Codings carry the versions its group states. A supplement the request, a scope value set (or one it
  imports) or a target code system would use is refused; a scope #id is the value set its ConceptMap contains.
- Each target concept is checked against its code system: unknown, the match carries a note; known and complete, a
  code it doesn't define adds an error parameter naming the code (the match is still returned as the map states it).
- result is true when some match maps to a concept by a relationship other than not-related-to, listed or not; with no
  match at all, a message says why. The same target is matched once. At most FHIR_TRANSLATE_MATCH_LIMIT matches are
  listed, as the stored path lists them, and a message says when there are more.
- ConceptMaps that name value sets in place of codes (an element's or target's valueSet, an unmapped valueSet) are
  refused, as not supported, rather than read in part.
"""
from collections import namedtuple
from contextlib import suppress

from django.conf import settings

from core.collections.models import Collection
from core.concept_maps.constants import (
    EQUIVALENT, MAP_TYPE_EXTENSION, NOT_RELATED_TO, RELATED_TO, SOURCE_IS_BROADER, SOURCE_IS_NARROWER)
from core.fhir import outcomes
from core.fhir.engine import messages
from core.fhir.engine.context import StoredRepository
from core.fhir.engine.definition import code_system_resolution, defined_codes
from core.fhir.engine.expand import refuse_supplements
from core.fhir.workspace.membership import membership_of
from core.fhir.workspace.requests import request_workspace

ELEMENT_COMMENT = 'http://hl7.org/fhir/6.0/StructureDefinition/extension-ConceptMap.group.element.comment'
UNMAPPED_RELATIONSHIP = 'http://hl7.org/fhir/5.0/StructureDefinition/extension-ConceptMap.group.unmapped.relationship'
NO_MAP = 'unmatched'  # an R4 target of this equivalence says there is no mapping, with a code or without one
# R4 equivalence -> R5 relationship, as HL7's R4/R5 ConceptMap conversion reads them
RELATIONSHIPS = {
    'equivalent': EQUIVALENT, 'equal': EQUIVALENT,
    'wider': SOURCE_IS_NARROWER, 'subsumes': SOURCE_IS_NARROWER,
    'narrower': SOURCE_IS_BROADER, 'specializes': SOURCE_IS_BROADER,
    'relatedto': RELATED_TO, 'inexact': RELATED_TO,
    'disjoint': NOT_RELATED_TO,
}
# R5 relationship -> R4 equivalence
EQUIVALENCES = {
    EQUIVALENT: 'equivalent', RELATED_TO: 'relatedto', SOURCE_IS_NARROWER: 'wider', SOURCE_IS_BROADER: 'narrower',
    NOT_RELATED_TO: 'disjoint',
}
UNMAPPED_MODES = {'provided': 'use-source-code'}  # R4's name for an R5 mode
# The inputs that name the concept to translate, by its part: R5's names, then R4's
SOURCE_SIDE = {'code': ('sourceCode', 'code'), 'system': ('sourceSystem', 'system'),
               'version': ('sourceVersion', 'version'), 'coding': ('sourceCoding', 'coding'),
               'concept': ('sourceCodeableConcept', 'codeableConcept')}
TARGET_SIDE = {'code': ('targetCode', 'targetcode'), 'system': ('targetSystem', 'targetsystem'),
               'version': ('targetVersion',), 'coding': ('targetCoding',), 'concept': ('targetCodeableConcept',)}
MAX_DELEGATION = 10  # other-map hops followed for one code before the chain counts as circular

Concept = namedtuple('Concept', 'system code version display')
Target = namedtuple('Target', 'code display relationship comment conditional map_type', defaults=(False, None))
Element = namedtuple('Element', 'code display comment no_map targets')  # no_map: its comment, '' for none; else None
Unmapped = namedtuple('Unmapped', 'mode code display relationship other_map')
Group = namedtuple('Group', 'source source_version target target_version elements unmapped')


def canonical_parts(value):
    """(url, version) of a canonical that may carry |version."""
    url, _, version = (value or '').partition('|')
    return url or None, version or None


def extension_value(element, url):
    """The text of an element's first extension with this url (a code or a string), or None (none for an
    extension that isn't a list)."""
    extensions = element.get('extension')
    if not isinstance(extensions, list):
        return None
    return next((value for ext in extensions if isinstance(ext, dict) and ext.get('url') == url
                 for key, value in ext.items() if key in ('valueCode', 'valueString')), None)


def map_type_of(target):
    """A carried target's OCL map type, as a ConceptMap write reads it: the valueString of its one map-type extension,
    else None (one with another value[x], or two of them, gives none)."""
    extensions = target.get('extension')
    carried = [ext for ext in extensions if isinstance(ext, dict) and ext.get('url') == MAP_TYPE_EXTENSION] if \
        isinstance(extensions, list) else []
    return carried[0].get('valueString') if len(carried) == 1 else None


def says_no_map(target):
    """Whether an R4 target says there is no mapping: unmatched, or with neither a code nor an equivalence. Not one
    that says so under conditions (dependsOn): it's refused where it would match, as any such target is."""
    if target.get('dependsOn'):
        return False
    return target.get('equivalence') == NO_MAP or not (target.get('code') or target.get('equivalence'))


class MapView:
    """One ConceptMap the request carries, R4 or R5, read the R5 way."""

    def __init__(self, resource):
        self.resource, data = resource, resource.data
        self.url, self.version = data.get('url'), data.get('version')
        self.source_scope = next((data[key] for key in (
            'sourceScopeUri', 'sourceScopeCanonical', 'sourceUri', 'sourceCanonical') if data.get(key)), None)
        self.target_scope = next((data[key] for key in (
            'targetScopeUri', 'targetScopeCanonical', 'targetUri', 'targetCanonical') if data.get(key)), None)
        self.groups = [self.group(item, index) for index, item in enumerate(data.get('group') or [])]

    @property
    def canonical(self):
        return f'{self.url}|{self.version}' if self.version else self.url

    def refuse_value_sets(self, path):
        raise messages.issue('error', 'not-supported', 'not-supported', 'translate_value_set_in_map',
                             expression=path, concept_map=self.canonical, path=path)

    def group(self, item, index):
        self.check_versions(item, index)
        source, source_version = canonical_parts(item.get('source'))
        target, target_version = canonical_parts(item.get('target'))
        elements = []
        for at, element in enumerate(item.get('element') or []):
            path = f'ConceptMap.group[{index}].element[{at}]'
            if element.get('valueSet'):
                self.refuse_value_sets(path)
            targets, no_map = [], '' if element.get('noMap') else None
            for number, mapped in enumerate(element.get('target') or []):
                if mapped.get('valueSet'):
                    self.refuse_value_sets(f'{path}.target[{number}]')
                if says_no_map(mapped):
                    no_map = no_map or mapped.get('comment') or ''
                    continue
                targets.append(Target(
                    mapped.get('code'), mapped.get('display'),
                    mapped.get('relationship') or RELATIONSHIPS.get(mapped.get('equivalence')), mapped.get('comment'),
                    bool(mapped.get('dependsOn')), map_type_of(mapped)))
            elements.append(Element(element.get('code'), element.get('display'),
                                    extension_value(element, ELEMENT_COMMENT), no_map, targets))
        return Group(source, item.get('sourceVersion') or source_version, target,
                     item.get('targetVersion') or target_version, elements, self.unmapped(item.get('unmapped'), index))

    def check_versions(self, item, index):
        """An R4 group's sourceVersion and targetVersion are text: anything else is a 400 naming the element."""
        for key in ('sourceVersion', 'targetVersion'):
            if item.get(key) is not None and not isinstance(item.get(key), str):
                raise outcomes.InvalidError(f'The ConceptMap {self.canonical} is not valid: ConceptMap.group[{index}].'
                                            f'{key} must be text.', expression=f'ConceptMap.group[{index}].{key}')

    def unmapped(self, item, index):
        if not isinstance(item, dict) or not item.get('mode'):
            return None
        if item.get('valueSet'):
            self.refuse_value_sets(f'ConceptMap.group[{index}].unmapped')
        stated = [ext for ext in item.get('extension') or [] if ext['url'] == UNMAPPED_RELATIONSHIP]
        if stated and not extension_value(item, UNMAPPED_RELATIONSHIP):
            path = f'ConceptMap.group[{index}].unmapped.extension'
            raise outcomes.InvalidError(f'The ConceptMap {self.canonical} is not valid: {path} must give the '
                                        'relationship as a code.', expression=path)
        return Unmapped(
            UNMAPPED_MODES.get(item['mode'], item['mode']), item.get('code'), item.get('display'),
            item.get('relationship') or extension_value(item, UNMAPPED_RELATIONSHIP) or RELATED_TO,
            item.get('otherMap') or item.get('url'))


def coding_concept(value, name):
    """A Coding input as a Concept: a 400 naming the input when it isn't a Coding of text parts."""
    parts = [value.get(key) for key in ('system', 'code', 'version', 'display')] if isinstance(value, dict) else None
    if parts is None or not all(part is None or isinstance(part, str) for part in parts):
        raise outcomes.InvalidError(f"'{name}' must be a Coding.", expression=name)
    return Concept(*(part or None for part in parts))


def first(parameters, *names):
    """The first of the inputs given, by name, as given."""
    return next((parameters.get(name) for name in names if parameters.get(name) not in (None, '')), None)


def first_text(parameters, *names):
    """The first of the text inputs given, by name; one that isn't text is a 400 naming it."""
    return next((parameters.text(name) for name in names if parameters.get(name) not in (None, '')), None)


class Request(namedtuple('Request', 'concepts reverse answer_system source_scope target_scope')):
    """What a $translate asks: the concepts, which way, the system asked for and the scopes."""

    @classmethod
    def read(cls, parameters):
        reverse = parameters.boolean('reverse') is True
        if first(parameters, *TARGET_SIDE['code'], *TARGET_SIDE['coding'], *TARGET_SIDE['concept']) is not None:
            # the target concept is named: the maps are read from their target side
            concepts, reverse = cls.concepts_of(parameters, **TARGET_SIDE), True
            answer_system = first(parameters, 'sourceSystem', 'system')
        else:
            concepts = cls.concepts_of(parameters, **SOURCE_SIDE)
            answer_system = first(parameters, 'targetSystem', 'targetsystem')
        return cls(concepts, reverse, answer_system, first_text(parameters, 'sourceScope', 'source'),
                   first_text(parameters, 'targetScope', 'target'))

    @staticmethod
    def concepts_of(parameters, code, system, version, coding, concept):  # pylint: disable=too-many-arguments
        """The concepts named (each argument: the inputs that can name that part, R5's then R4's): a code and its
        system, else a Coding, else each coding of a CodeableConcept. One that isn't of its type is a 400 naming the
        input."""
        given = first_text(parameters, *code)
        if given is not None:
            return [Concept(first_text(parameters, *system), given, first_text(parameters, *version), None)]
        name = next((name for name in coding if parameters.get(name) not in (None, '')), None)
        if name is not None:
            return [coding_concept(parameters.get(name), name)]
        name = next((name for name in concept if parameters.get(name) not in (None, '')), None)
        if name is None:
            return []
        codings = parameters.get(name).get('coding') if isinstance(parameters.get(name), dict) else None
        if not isinstance(codings, list):
            raise outcomes.InvalidError(f"'{name}' must be a CodeableConcept with a list of codings.", expression=name)
        return [coding_concept(item, name) for item in codings]


def value_set_reader(context, canonical, container=None):
    """What answers whether a code (system, code, version) is in the value set a scope names (#id: one its ConceptMap
    contains), as OCL's evaluation in the request's workspace answers it (core.fhir.workspace.membership): True, False,
    or None when that can't be settled (an unknown code system; a value set the request can't resolve, or one given
    without its definition, as $expand won't reuse an expansion either). One OCL stores is read through its stored
    expansion, as ValueSet $validate-code reads it. A supplement the value set, or one it imports, needs is refused."""
    workspace = context.workspace
    value_set = scope_value_set(workspace, canonical, container)
    if isinstance(value_set, StoredRepository):
        stored = membership_of(context, workspace, value_set)

        def in_stored(system, code, version):
            context.refuse_stored_supplements(stored.provider, [system])
            return stored.matches(system, code, version).result if system else None  # of no code system: undecided
        return in_stored
    if value_set is None or not value_set.data.get('compose'):  # undecided
        if value_set is not None:  # given without its definition (an expansion alone)
            context.refuse_supplements(value_set)
        return lambda *_: None
    compose = membership_of(context, workspace, value_set)
    refuse_supplements(context, compose.definition)  # a supplement it, or one it imports, would use
    return lambda system, code, version: compose.matches(system, code, version).result


def scope_value_set(workspace, canonical, container=None):
    """The value set a scope names, as the workspace resolves it: a carried (or built-in) one (a TxResource; #id, one
    the ConceptMap contains), a StoredRepository for one OCL stores, or None."""
    if canonical.startswith('#'):
        return container.contained(canonical) if container is not None else None
    url, version = canonical_parts(canonical)
    found = workspace.resolve(Collection, url, version) if url else None
    if found is None:
        return None
    return workspace.carried_resource(found) or StoredRepository(found, url, version)


def as_coding(system, code, display=None, version=None):
    return {key: value for key, value in (('system', system), ('version', version), ('code', code),
                                          ('display', display)) if value}


class EnoughMatches(Exception):
    """No later match can change the answer: it lists all it may (FHIR_TRANSLATE_MATCH_LIMIT), and result is true."""


class Translation:  # pylint: disable=too-many-instance-attributes
    """One $translate over the maps chosen for it."""

    def __init__(self, context, request):
        self.context, self.request = context, request
        self.matches, self.used_maps, self.seen, self.matchers = [], [], set(), {}
        self.listed = []  # the (system, resolution, code) of each listed match's target, checked together (errors)
        # what many matches ask about, worked out once: the scopes' value sets, and the target code systems
        self.scopes, self.targets = {}, {}
        self.made = {}  # each match add() made, by its key, with the map it came from (None past the cap)
        self.result, self.more = False, False  # whether some match maps to a concept; whether some aren't listed

    def in_scope(self, scope, system, code, version, container=None):  # pylint: disable=too-many-arguments
        """Whether a code is in the value set a scope names (value_set_reader)."""
        key = (scope, id(container.data) if container is not None and scope.startswith('#') else None)
        if key not in self.scopes:
            self.scopes[key] = value_set_reader(self.context, scope, container)
        return self.scopes[key](system, code, version)

    def applies(self, view, concept):
        """Whether the concept is within the map's scope (the side it is read from): out only when it surely isn't."""
        scope = view.target_scope if self.request.reverse else view.source_scope
        return not scope or self.in_scope(
            scope, concept.system, concept.code, concept.version, view.resource) is not False

    def groups(self, view, concept):
        """The map's groups for the concept's system (and its version, when both say one) and the system asked
        for."""
        for group in view.groups:
            near, far = (group.target, group.source) if self.request.reverse else (group.source, group.target)
            near_version = group.target_version if self.request.reverse else group.source_version
            if near != concept.system or self.request.answer_system and far != self.request.answer_system:
                continue
            if concept.version and near_version and near_version != concept.version:
                continue
            yield group

    def translate(self, view, concept, origin=None, depth=0):
        """Add the matches this map gives the concept (origin: the map entered, when this one was delegated to)."""
        origin = origin or view
        for group in self.groups(view, concept):
            self.context.check_time()
            same = self.code_matcher(concept.system, (group.target_version if self.request.reverse
                                                      else group.source_version) or concept.version)
            if self.request.reverse:
                found = [(element, target) for element in self.scanned(group.elements) for target in element.targets
                         if same(target.code, concept.code)]
                for element, target in found:
                    self.add(group, origin, Concept(group.source, element.code, group.source_version,
                                                    element.display), element, target)
                continue
            elements = [element for element in self.scanned(group.elements) if same(element.code, concept.code)]
            source = concept._replace(version=group.source_version) if group.source_version else concept
            for element in elements:
                if element.no_map is not None:
                    self.add_no_map(origin, source, element)
                for target in element.targets:
                    self.add(group, origin, source, element, target)
            if not elements and group.unmapped:
                self.unmapped(view, group, origin, (concept, source), depth)

    def scanned(self, elements):
        """A group's elements, read within the request's deadline."""
        for index, element in enumerate(elements):
            if index % 100 == 0:
                self.context.check_time()
            yield element

    def code_matcher(self, system, version):
        """How the concept's code is compared with a map's: as that version of its code system compares codes
        (ignoring case when it isn't case-sensitive), exactly when the request doesn't know the code system."""
        if (system, version) not in self.matchers:
            resolution = code_system_resolution(self.context, self.context.workspace, system, version) \
                if system else None
            provider = resolution.provider if resolution is not None else None
            if provider is not None:
                fold = not provider.is_case_sensitive()
            else:  # a code system the request carries without its concepts still says how it compares codes
                fold = getattr(resolution, 'resource', None) is not None and \
                    resolution.resource.get('caseSensitive') is False
            self.matchers[(system, version)] = (lambda left, right: left == right or bool(
                left and right and left.casefold() == right.casefold())) if fold else \
                (lambda left, right: left == right)
        return self.matchers[(system, version)]

    def unmapped(self, view, group, origin, concepts, depth):  # pylint: disable=too-many-arguments
        """The group's answer for a code it has no element for. `concepts`: the concept asked about (what a delegated
        map is asked), and the same in the group's source version (what a fixed or use-source-code match is from)."""
        concept, source = concepts
        unmapped = group.unmapped
        if unmapped.mode == 'fixed' and unmapped.code:
            self.add(group, origin, source, None, Target(unmapped.code, unmapped.display, unmapped.relationship, None))
        elif unmapped.mode == 'use-source-code':
            self.add(group, origin, source, None, Target(concept.code, None, unmapped.relationship, None))
        elif unmapped.mode == 'other-map' and unmapped.other_map:
            if depth >= MAX_DELEGATION:
                raise messages.issue('error', 'processing', 'processing', 'translate_delegation_too_long',
                                     concept_map=origin.canonical, limit=MAX_DELEGATION)
            url, version = canonical_parts(unmapped.other_map)
            other = self.context.concept_map(url, version)
            if other is None or isinstance(other, StoredRepository):
                raise messages.issue('error', 'not-found', 'not-found', 'translate_other_map_not_found',
                                     other_map=unmapped.other_map, concept_map=view.canonical)
            other_view = MapView(other)
            if other_view.canonical not in self.used_maps:
                self.used_maps.append(other_view.canonical)
            if self.applies(other_view, concept):  # the delegated map's own scope still limits it
                self.translate(other_view, concept, origin, depth + 1)

    def add_no_map(self, origin, concept, element):
        key = ('noMap', origin.canonical, concept.system, concept.version, concept.code)
        if key in self.seen:
            return
        self.seen.add(key)
        comment, unmatched = element.comment or element.no_map, element.no_map if element.comment else None
        self.matched([
            {'name': 'noMap', 'valueBoolean': True},
            {'name': 'sourceConcept', 'valueCoding': as_coding(
                concept.system, concept.code, concept.display, concept.version)},
            {'name': 'originMap', 'valueCanonical': origin.canonical},
            *([{'name': 'sourceComment', 'valueString': comment}] if comment else []),
            *([{'name': 'targetComment', 'valueString': unmatched}] if unmatched else [])])

    def matched(self, parts):
        """Add a match, and return it; past those an answer lists, None: it counts towards result alone, and
        EnoughMatches once that's true."""
        self.result = self.result or any(
            part['name'] == 'relationship' and part['valueCode'] != NOT_RELATED_TO for part in parts)
        if len(self.matches) >= settings.FHIR_TRANSLATE_MATCH_LIMIT:
            self.more = True
            if self.result:
                raise EnoughMatches()
            return None
        self.matches.append({'name': 'match', 'part': parts})
        return self.matches[-1]

    def add(self, group, origin, source, element, target):  # pylint: disable=too-many-arguments
        """One match: the target concept of the group's target system, from the source concept. In reverse the
        source concept is the one found, so it's the one the request's sourceScope narrows; else the target is, by its
        targetScope. A target the map gives only under conditions (dependsOn) is refused: they aren't evaluated."""
        system = group.target
        if self.request.reverse:
            scope, found = self.request.source_scope, (source.system, source.code, group.source_version)
        else:
            scope, found = self.request.target_scope, (system, target.code, group.target_version)
        if scope and found[1] and self.in_scope(scope, *found) is False:
            return
        if target.conditional:
            raise messages.issue('error', 'not-supported', 'not-supported', 'translate_conditional_target',
                                 concept_map=origin.canonical, code=target.code or '')
        key = (source.system, source.version, source.code, system, group.target_version, target.code,
               target.relationship)
        if key in self.made:  # the same target again: from the same map, its map type is the match's too
            origin_map, match = self.made[key]
            if match is not None and origin_map == origin.canonical:
                self.with_map_type(match, target.map_type)
            return
        parts = [
            {'name': 'relationship', 'valueCode': target.relationship} if target.relationship else None,
            {'name': 'concept', 'valueCoding': as_coding(system, target.code, target.display, group.target_version)},
            {'name': 'sourceConcept', 'valueCoding': as_coding(source.system, source.code, source.display,
                                                            source.version)},
            {'name': 'originMap', 'valueCanonical': origin.canonical},
            {'name': 'sourceComment', 'valueString': element.comment} if element and element.comment else None,
            {'name': 'targetComment', 'valueString': target.comment} if target.comment else None,
        ]
        resolution = self.target_system(system, group.target_version)  # its refusals come before the match counts
        match = self.matched([part for part in parts if part])
        self.made[key] = (origin.canonical, match)
        if match is None:
            return
        note = self.target_note(system, resolution, target.code)
        if note:
            match['part'].append(note)
        self.with_map_type(match, target.map_type)

    @staticmethod
    def with_map_type(match, map_type):
        """The match carries the target's OCL map type in OCL's map-type extension, once, as a stored match does."""
        extension = {'url': MAP_TYPE_EXTENSION, 'valueString': map_type}
        if isinstance(map_type, str) and map_type.strip() and extension not in match.get('extension', []):
            match.setdefault('extension', []).append(extension)

    def target_system(self, system, version):
        """The resolution of a target code system, once a request; a supplement it would use is refused."""
        if (system, version) not in self.targets:
            resolution = code_system_resolution(self.context, self.context.workspace, system, version)
            self.context.refuse_supplements(
                systems=[f'{system}|{resolution.version}' if resolution.version else system])
            self.targets[(system, version)] = resolution
        return self.targets[(system, version)]

    def target_note(self, system, resolution, code):
        """A note part when the target's code system is unknown; the code of one that can be read is checked later, with
        the others (errors)."""
        if resolution.provider is not None:
            self.listed.append((system, resolution, code))
            return None
        if resolution.row is not None:  # OCL stores it: the stored path's to check, not this one's
            return None
        return {'name': 'note',
                'valueString': messages.text('translate_target_system_unknown', system=system, code=code)}

    def errors(self):
        """An error parameter for each listed target code its code system, a complete one, doesn't define: the codes of
        each code system are looked up together."""
        codes = {}  # each source version (it may be named with its version and without): its resolution and codes
        for _, resolution, code in self.listed:
            if resolution.provider.content_mode() == 'complete':
                codes.setdefault(resolution.source_version.id, (resolution, []))[1].append(code)
        defined = {key: defined_codes(self.context.workspace, *asked) for key, asked in codes.items()}
        return [{'name': 'error', 'valueString': messages.text('translate_target_code_invalid', code=code,
                                                               system=system)}
                for system, resolution, code in self.listed
                if code not in defined.get(resolution.source_version.id, [code])]

    def answer(self, views):
        with suppress(EnoughMatches):
            self.translate_all(views)
        errors = self.errors()
        self.context.check_time()
        answer = [{'name': 'result', 'valueBoolean': self.result}]
        if self.more:
            answer.append({'name': 'message', 'valueString': messages.text(
                'translate_more', limit=settings.FHIR_TRANSLATE_MATCH_LIMIT)})
        elif not self.matches:
            answer.append({'name': 'message', 'valueString': self.no_match_message()})
        answer += self.matches
        answer += [{'name': 'used-conceptmap', 'valueUri': canonical} for canonical in self.used_maps]
        answer += errors
        return answer

    def translate_all(self, views):
        """Each concept by each map that applies to it."""
        for concept in self.request.concepts:
            if not concept or not concept.code:
                continue
            scope = self.request.target_scope if self.request.reverse else self.request.source_scope
            if scope and self.in_scope(scope, concept.system, concept.code, concept.version) is False:
                continue
            for view in views:
                self.context.check_time()
                if self.applies(view, concept):
                    self.translate(view, concept)

    def no_match_message(self):
        concept = next((item for item in self.request.concepts if item and item.code), None)
        if concept is None:
            return messages.text('translate_no_concept')
        named = f'{concept.system}#{concept.code}' if concept.system else concept.code
        if self.request.answer_system:
            return messages.text('translate_no_map_to', concept=named, target=self.request.answer_system)
        return messages.text('translate_no_map', concept=named)


def translate(parameters, context):
    """$translate's output parameters for the request; a StoredRepository for a url naming a map OCL stores."""
    url, piped = canonical_parts(first_text(parameters, 'url'))
    version = parameters.text('conceptMapVersion') or piped
    if url:
        found = context.concept_map(url, version)
        if isinstance(found, StoredRepository):
            return found
        if found is None:
            raise messages.issue('error', 'not-found', 'not-found', 'translate_map_not_found', expression='url',
                                 http_status=404, concept_map=f'{url}|{version}' if version else url)
        views = [MapView(found)]
    else:
        views = []
        for resource in context.resources.all('ConceptMap'):
            context.check_time()
            views.append(MapView(resource))
    request = Request.read(parameters)
    if not any(concept and concept.code for concept in request.concepts):
        raise messages.issue('error', 'required', 'invalid-data', 'translate_no_concept', http_status=400)
    with request_workspace(context, parameters, context.stored.resolver) as workspace:
        in_play = [code_system_resolution(context, workspace, concept.system, concept.version)
                   for concept in request.concepts if concept and concept.system]
        context.refuse_supplements(systems=[f'{item.system}|{item.version}' if item.version else item.system
                                            for item in in_play])
        translation = Translation(context, request)
        if not url and stored_mappings_answer(context, request, in_play) and not any(
                next(translation.groups(view, concept), None) and translation.applies(view, concept)
                for view in views for concept in request.concepts if concept):
            return StoredRepository(None, None)  # no carried map is about these stored codes: OCL's own mappings answer
        return translation.answer(views)


def stored_mappings_answer(context, request, in_play):
    """Whether OCL's own mappings could answer the request: the concepts' code systems are stored, or the one asked
    for is (in reverse, the stored mappings are read from it); and any scope the request sets is a value set OCL
    stores, which the stored path reads too (one the request carries, only the engine reads)."""
    if any(scope and not isinstance(scope_value_set(context.workspace, scope), StoredRepository)
           for scope in (request.source_scope, request.target_scope)):
        return False
    if in_play and all(item.row is not None for item in in_play):
        return True
    return bool(request.answer_system) and code_system_resolution(
        context, context.workspace, request.answer_system).row is not None


def as_r4(parameters):
    """$translate's output parameters with R4's names: each match's relationship as its equivalence, and its
    originMap also as source."""
    def match_r4(parts):
        result = []
        for part in parts:
            if part.get('name') == 'relationship':
                result.append({'name': 'equivalence', 'valueCode': EQUIVALENCES.get(part['valueCode'], 'relatedto')})
            else:
                result.append(part)
                if part.get('name') == 'originMap':
                    result.append({'name': 'source', 'valueCanonical': part['valueCanonical']})
        return result
    return [{**item, 'part': match_r4(item['part'])} if item.get('name') == 'match' else item for item in parameters]
