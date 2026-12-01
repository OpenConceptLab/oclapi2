"""
Whether a value set holds a code, as OCL's own evaluation answers it over the request's workspace
(core.fhir.workspace): what ValueSet $validate-code and $translate's scope check ask, one code at a time.

- The value set's definition is read as core.fhir.engine.definition reads it: its includes and excludes, the code
  system version each names as the workspace resolves it, the value sets it imports, and the IG's checks of it. Each
  include is then evaluated on its own by OCL's expansion model (Expansion.add_references, under the workspace's
  evaluation and the request's version parameters), narrowed to the code asked about (ExpansionEvaluation
  .narrowed_to), with the value set's exclusions applied as OCL applies them: the code is a member when one include's
  evaluation holds it. A value set reached by several routes is prepared once for the request.
- With a coding's own version, an include of its code system that can be at that version (it states that version or
  a wildcard matching it; or states none, isn't forced, and the code system has that version) is evaluated at it, and
  when one can, only those count, as the IG's version cases have it: an include of 1.x.x holds a 1.0.0 coding at 1.0.0.
- Where OCL can't say, the answer is open (None), not a no: an include whose code system or version doesn't resolve,
  or whose content is not present, unless what it lists leaves the code out; a fragment that doesn't have the code,
  unless an import of the same include doesn't hold it; an import that can't be found, or is itself open; an
  exclusion of the code whose code system doesn't resolve (one that lists codes or filters in a version it states
  keeps to that version, as the exclusion itself would).
- A filter OCL can't apply to the version an include is evaluated in is refused before anything is evaluated, as the
  definition's error (vs-invalid: a regex that can't run, a property the code system doesn't have;
  core.fhir.engine.definition.filter_refusal).
- A value set OCL stores (StoredMembership) that a carried one imports is read as $expand reads it: by OCL's evaluation
  of the import (core.collections.imports), narrowed to the code. Its stored expansion is read, as the stored
  $validate-code reads it (core.fhir.ops.validate_code.member), where nothing the request brings can change what it
  holds; otherwise it's evaluated again under the request's version parameters. One a CodeableConcept's several codings
  are checked against is read through its stored expansion.
"""
from collections import namedtuple
from functools import cached_property

from core.collections.constants import CONCEPT_REFERENCE_TYPE
from core.collections.models import Collection
from core.common.utils import split_canonical
from core.common.versions import is_wildcard, matches as version_matches, order_key
from core.fhir.engine import messages
from core.fhir.engine.context import StoredRepository
from core.fhir.engine.definition import DefinitionReader, StoredImport, ValueSetInfo, code_system_resolution, \
    filter_refusal, has_code, unique
from core.fhir.engine.outcome import Issue
from core.fhir.parameters import Coding
from core.fhir.ops.concepts import fhir_code, listed_concepts, listed_entry
from core.fhir.stored import StoredCodeSystemProvider, StoredValueSet, release_of, value_set_status
from core.fhir.engine.supplemented import refuse_on_stored
from core.fhir.workspace.readers import readers_of
from core.fhir.workspace.workspace import stored_forms

# system, version, code; provider and concept (the code system's reader and its concept: None for a stored import's
# member without one); vs_concept, the value set's own entry for it when enumerated; source, the include (its
# `resolution`) it came from; row, the MemberRow OCL's evaluation selected (None for a stored import's member)
Member = namedtuple('Member', 'system version code provider concept vs_concept source row', defaults=(None,))
Membership = namedtuple('Membership', 'result members unknown')
INCONCLUSIVE = Membership(None, [], [])  # an import that can't say, though it may: no open answer of its own
# An include at a version: `at`, the version it's evaluated at (None: as the version rules choose), its resolution, and
# the Include itself
At = namedtuple('At', 'at resolution include')


def is_newer(version, than, algorithm=None):
    """Whether `version` is newer than `than`, by the one order_key that orders both"""
    key = order_key([version, than], algorithm)
    return key(version) > key(than)


class Include:  # pylint: disable=too-many-instance-attributes
    """One include (or exclude) of a carried value set (a definition Part), evaluated by OCL for one code at a time."""

    def __init__(self, membership, part):
        self.membership, self.part = membership, part
        self.system, self.stated, self.concepts, self.filters = \
            part.system, part.version_stated, part.concepts, part.filters
        self.resolutions, self.evaluations = {None: part.resolution}, {}
        refusal = filter_refusal(membership.workspace, part)
        if refusal is not None:  # a filter OCL can't apply to the version it's evaluated in
            raise refusal
        self.imports = [membership.membership_for(imported) for imported in part.imports]

    @property
    def workspace(self):
        return self.membership.workspace

    @property
    def context(self):
        return self.membership.context

    # --- its code system ---
    def resolution(self, at=None):
        """Its code system's resolution (a CodeSystemResolution), at `at` when given (a coding's own version), else as
        the version rules choose; None for an include of value sets alone."""
        if not self.system:
            return None
        if at not in self.resolutions:
            self.resolutions[at] = code_system_resolution(self.context, self.workspace, self.system, at, rules=False)
        return self.resolutions[at]

    def can_be(self, version):
        """Whether it can be at a coding's own version: it is that version; or its wildcard, or (stating none, and not
        forced) the versions known, include it."""
        resolution = self.resolution()
        if resolution is None or not version:
            return False
        if version == resolution.version:
            return True
        if resolution.how == 'forced':
            return False
        if self.stated:
            return is_wildcard(self.stated) and version_matches(self.stated, version)
        return version in resolution.known_versions

    def at(self, version):
        """Itself at a coding's own version when it can be at it, and its code system has it; else as the rules
        choose (an At)."""
        default = self.resolution()
        if not self.can_be(version) or version == default.version:
            return At(None, default, self)
        alternate = self.resolution(version)
        if alternate.provider is None:
            return At(None, default, self)
        refusal = filter_refusal(self.workspace, self.part, alternate)
        if refusal is not None:  # a filter OCL can't apply to that version
            raise refusal
        return At(version, alternate, self)

    # --- what it holds ---
    def lists(self, code, provider=None):
        """Whether its listing (if any) could name the code: as its code system compares codes; with that code system
        unread, a code it lists in another case may be it."""
        if not self.concepts:
            return True
        named = [item.get('code') for item in self.concepts if isinstance(item.get('code'), str)]
        if code in named:
            return True
        fold = provider is None or not provider.is_case_sensitive()
        return fold and code.casefold() in {item.casefold() for item in named}

    def evaluated(self, key, item, at, codes, exclusions, imports=False):  # pylint: disable=too-many-arguments
        """The expansion of an include (as a compose gives it: `item`) of its code system alone (with the value sets it
        imports, when imports is True), at `at`, narrowed to `codes`, and with the value set's exclusions unless
        exclusions is False: once a request for `key`."""
        key = (*key, at, exclusions)
        if key not in self.evaluations:
            references = self.workspace.item_references(self.membership.loaded, item, at_version=at, imports=imports)
            self.evaluations[key] = self.workspace.evaluate(self.membership.loaded, references, codes, exclusions)
        return self.evaluations[key]

    def codes_for(self, source, code):
        """The forms of a code its evaluation at source.at is narrowed to: those OCL may store it in, and, in a carried
        code system that isn't case-sensitive, as its reader spells it (Unicode folds case, which a database comparison
        doesn't)."""
        codes = set(stored_forms(code))
        provider = source.resolution.provider
        if self.workspace.carried_resource(source.resolution.source_version) is not None and \
                not provider.is_case_sensitive() and (concept := provider.locate(code)) is not None:
            codes.add(provider.code(concept))
        return codes

    def held(self, source, code, exclusions=True):
        """The MemberRow of the code in what its code system part selects (at source.at), after the value set's
        exclusions unless exclusions is False; None when it's not there (looked for in codes_for's forms)."""
        exclusions = exclusions and bool(self.membership.excludes)
        expansion = self.evaluated(('include', code), self.part.data, source.at, self.codes_for(source, code),
                                   exclusions)
        return self.workspace.held_row(expansion, self.system, code, source.resolution.version,
                                       source.resolution.source_version.id)

    def held_within(self, reference, code, version):
        """
        Whether a value set OCL stores that it imports (`reference`, as the include names it) holds the code where its
        code system part does: OCL's evaluation of that part with that import alone (an intersection, which OCL
        evaluates release by release: core.collections.member_versions), narrowed to the code, as $expand evaluates
        the include. Asked once its code system part holds the code, so that part can be read.
        """
        source = self.at(version)
        item = {**self.part.data, 'valueSet': [reference]}
        expansion = self.evaluated(('within', reference, code), item, source.at, self.codes_for(source, code), False,
                                   imports=True)
        return self.workspace.held_row(expansion, self.system, code, source.resolution.version,
                                       source.resolution.source_version.id) is not None

    def member(self, source, row):
        """A member read from the row OCL's evaluation selected (core.fhir.workspace.readers)."""
        found = readers_of(self.workspace, self.context.deadline).members([row])
        provider, concept = (found[0].provider, found[0].concept) if found else (source.resolution.provider, None)
        code = provider.code(concept) if concept is not None else row.code
        # in the release OCL's evaluation used, which a version parameter naming the repository otherwise than the
        # include does may make another than the include's own resolution
        return Member(self.system, row.version, code, provider, concept, self.entry_for(code, provider), source, row)

    def entry_for(self, code, provider):
        """The value set's own entry for a code it lists, matched as the release that supplied the member compares
        codes (its provider), or None."""
        fold = not provider.is_case_sensitive()
        return next((item for item in self.concepts if item.get('code') == code or (
            fold and isinstance(item.get('code'), str) and item['code'].casefold() == code.casefold())), None)

    def holds(self, system, code, version=None):  # pylint: disable=too-many-return-statements
        """
        (its members with this code, the resolutions that kept the answer open, whether an import did, whether the
        value set's exclusions took the code away). Its code system part is OCL's evaluation of it, narrowed to the
        code; each value set it imports is asked about the code (an intersection, as FHIR defines it); then the
        exclusions, as OCL applies them.
        """
        if not self.system:
            return self.imported_holds(system, code, version)
        if system != self.system:
            return [], [], False, False
        source = self.at(version)
        resolution, provider = source.resolution, source.resolution.provider
        if provider is None:  # can't be read: open, unless its listing settles it, or an import does
            unknown = [resolution] if self.lists(code) else []
            return [], [] if unknown and self.import_settles(system, code, version) else unknown, False, False
        row = self.held(source, code, exclusions=False)
        if row is None:  # a fragment can't say it hasn't the code, unless an import of the include does
            fragment = provider.content_mode() == 'fragment' and self.lists(code, provider) and \
                not has_code(self.workspace, resolution.source_version, code, provider)
            if fragment and not self.import_settles(system, code, version):
                return [], [resolution], False, False
            return [], [], False, False
        if self.imports:
            found, still_open, unknown = self.imports_say(system, code, version)
            if found is False:
                return [], [], False, False
            if still_open:
                return [], unknown, True, False
        row = self.held(source, code)
        if row is None:
            return [], [], False, True
        return [self.member(source, row)], [], False, False

    def imports_say(self, system, code, version):
        """(False when an import doesn't hold the code, else the first import's members when all hold it; whether one
        leaves it open; the resolutions that do). A value set OCL stores imported beside a code system is asked within
        that code system part (held_within); of value sets alone, more than one and one of them stored, OCL's evaluation
        of the include answers (together_say)."""
        if not self.system and len(self.imports) > 1 and any(is_stored(item) for item in self.imports):
            return self.together_say(system, code, version)
        still_open, unknown, members = False, {}, None
        for imported, reference in zip(self.imports, self.part.data.get('valueSet') or []):
            self.context.check_time()
            found = self.asked(imported, reference, system, code, version)
            if found is not None and found.result is False:
                return False, False, []
            if found is None or found.result is None:
                still_open = True
                unknown.update((id(item), item) for item in (found.unknown if found else []))
            elif members is None:
                members = found.members
        return (members if not still_open else None), still_open, list(unknown.values())

    def together_say(self, system, code, version):
        """
        imports_say() for value sets alone, more than one and one of them stored: OCL's evaluation of the include gives
        the members (held_together), as OCL intersects them (the first one's members, each in its version, that the
        others hold there). When the first one leaves the answer open, the others are asked as when all are carried:
        a no settles it, and what they leave open (an unknown version) counts too. Otherwise another's open answer is
        judged in the releases OCL's evaluation keeps once the value set's exclusions apply (survives): those of the
        members they leave, else, where it holds none, those of the first one's members they leave; each is asked about
        the code in each of those releases (probe), and only its open answers count. With no such release, nothing is
        open.
        """
        pairs = list(zip(self.imports, self.part.data.get('valueSet') or []))
        self.context.check_time()
        found = self.asked(*pairs[0], system, code, version)
        if found is None or found.result is None:  # the others' answers count too: a no, or an unknown version
            unknown = {id(item): item for item in (found.unknown if found else [])}
            for imported, reference in pairs[1:]:
                answer = self.probe(imported, reference, system, code, version, in_release=False)
                if answer is not None and answer.result is False and not (found and found.members):
                    return False, False, []  # (open with members of its own, OCL may hold them in their releases)
                unknown.update((id(item), item) for item in (answer.unknown if answer else []))
            return None, True, list(unknown.values())
        first = found.members if found.result else []
        members = self.held_together(system, code, version, first)
        kept = [member for member in members if self.survives(member)]
        if members and not kept:  # the value set's exclusions take them away (imported_holds says so)
            return members, False, []
        releases = unique(member.version for member in kept or [item for item in first if self.survives(item)])
        unknown = {}
        for imported, reference in pairs[1:]:
            for release in releases:
                answer = self.probe(imported, reference, system, code, release)
                if answer is None or (answer.result is None and answer is not INCONCLUSIVE):
                    unknown.update((id(item), item) for item in (answer.unknown if answer else []))
                    unknown.setdefault(('open', id(imported)), None)
        if unknown:
            return None, True, [item for item in unknown.values() if item is not None]
        return (members, False, []) if members else (False, False, [])

    def probe(self, imported, reference, system, code, release, in_release=True):  # pylint: disable=too-many-arguments
        """
        An import's answer for the code in `release`. In a release OCL's evaluation keeps (in_release), it's asked only
        whether it leaves the answer open (no answer it gives is a no): a carried one whose includes of the code system
        can't be at that release is no open answer there. A filter of one of its includes it can't apply in the release
        asked about (OCL's evaluation of the include doesn't fail on it) is no answer: None, inconclusive.
        """
        self.context.check_time()
        if in_release and release and isinstance(imported, ValueSetMembership) and not any(
                not include.system for include in imported.includes):
            own = [include for include in imported.includes if include.system == system]
            if own and not any(include.can_be(release) for include in own):  # it can't hold the code in that release
                return Membership(False, [], [])
        try:
            return self.asked(imported, reference, system, code, release)
        except Issue as refused:
            if refused.tx_issue_type != 'vs-invalid':
                raise
            return Membership(False, [], []) if in_release else INCONCLUSIVE

    def survives(self, member):
        """Whether the value set's own rules leave a member found through an import: compose.inactive (left_out) and its
        exclusions, as OCL applies them (candidate_kept)"""
        return not self.membership.left_out(member) and (not self.membership.excludes or self.candidate_kept(member))

    def held_together(self, system, code, version, first):
        """
        The members of the code in OCL's evaluation of an include of value sets alone, narrowed to the code, as $expand
        evaluates it: one read from each of its rows (with a coding's own version, only those it names), with each
        entry the first one has for the code in that release (`first`: its members, each kept apart by the include it
        came from), else its first entry. Each is checked as a stored import's member is, in every release it's in.
        """
        expansion = self.evaluated(('together', code), self.part.data, None, set(stored_forms(code)), False,
                                   imports=True)
        rows = held_in(self.workspace, expansion, system, code, version)
        entry = next((member.vs_concept for member in first if member.vs_concept), None)
        found = []
        for member in read_members(self.workspace, self.context.deadline, system, rows):
            own = [item for item in first if item.version == member.version]
            found += [member._replace(vs_concept=item.vs_concept, source=At(
                None, None, item.source.include if item.source is not None else self)) for item in own] or [
                    member._replace(vs_concept=entry)]
        return found

    def asked(self, imported, reference, system, code, version):  # pylint: disable=too-many-arguments
        """An import's Membership for the code, or None when it isn't found"""
        if imported is None:
            return None
        if self.system and is_stored(imported):
            return Membership(self.held_within(reference, code, version), [], [])
        return imported.matches(system, code, version)

    def import_answers(self, system, code, version):
        """Each import's answer for the code (True, False, or None: open, or not found), as they're asked"""
        return (imported.matches(system, code, version).result if imported is not None else None
                for imported in self.imports)

    def import_settles(self, system, code, version):
        """Whether an import of the same include doesn't hold the code (which settles what its code system leaves
        open): the imports are asked until one doesn't."""
        return any(answer is False for answer in self.import_answers(system, code, version))

    def imported_holds(self, system, code, version):
        """An include of value sets alone: what they all hold (each member keeping its own include), unless the value
        set's exclusions take it away, as OCL applies them to the member's code in the member's version."""
        found, still_open, unknown = self.imports_say(system, code, version)
        if found is False:
            return [], [], False, False
        if still_open:
            return [], unknown, True, False
        members = [member if member.source else member._replace(source=At(None, None, self)) for member in found or []
                   if not self.membership.left_out(member)]
        kept = [member for member in members if not self.membership.excludes or self.candidate_kept(member)]
        return kept, [], False, bool(members) and not kept

    def candidate_kept(self, member):
        """Whether the value set's exclusions, as OCL applies them, leave a member found through an import: OCL's
        evaluation of a reference to that code in that version, with the exclusions."""
        item = {'system': member.system, 'concept': [{'code': member.code}]}
        if member.version:
            item['version'] = member.version
        expansion = self.evaluated(('candidate', member.system, member.version, member.code), item, None,
                                   set(stored_forms(member.code)), True)
        return self.workspace.held_row(expansion, member.system, member.code, member.version,
                                       member.row.source_version_id if member.row is not None else None) is not None

    def may_remove(self, member):
        """
        As an exclude: whether it may take a member away though it can't say (else OCL's exclusion decides, or it
        can't). Its code system part can't say when its code system can't be read, or is a fragment that hasn't the
        code, and it lists the code (if it lists any); a value set it imports can't when its own answer is open. As
        FHIR intersects them, any part that doesn't hold the code settles it: it doesn't remove it. One that lists
        codes or filters in a version it states keeps to that version (with the value set's versionsMatch false, every
        exclude does), as the exclusion itself would.
        """
        if self.system:
            resolution = self.resolution()
            if resolution.system != member.system or self.scoped_away(member, resolution):
                return False
        answers = []
        for answer in self.import_answers(member.system, member.code, member.version):
            if answer is False:  # it doesn't hold the code: no import after it can change that
                return False
            answers.append(answer)
        if not self.system:
            return None in answers
        provider = resolution.provider
        if provider is None or (provider.content_mode() == 'fragment' and not has_code(
                self.workspace, resolution.source_version, member.code, provider)):
            return self.lists(member.code, provider)
        # its code system part can be read: open only if an import is, and that part selects the code
        return None in answers and self.held(self.at(member.version), member.code, exclusions=False) is not None

    def scoped_away(self, member, resolution):
        """Whether, as an exclude, it keeps to a version it states that isn't the member's"""
        versions_match = self.membership.definition.versions_match
        scoped = versions_match == 'false' or (
            bool(self.stated) and bool(self.concepts or self.filters) and versions_match != 'true')
        return scoped and member.version != resolution.version

    def check_filters_at(self, member):
        """As an exclude OCL applies to a member's release (one stating no version, or of a version it doesn't keep
        to): its filters are checked in that release too, as they are in its own (filter_refusal)."""
        if not self.filters or not self.system or self.system != member.system or self.stated or \
                self.membership.definition.versions_match == 'false':  # (then it keeps to its own release)
            return
        resolution = self.resolution()
        if member.version is None or member.version == resolution.version:
            return
        alternate = self.resolution(member.version)
        refusal = filter_refusal(self.workspace, self.part, alternate) if alternate.provider is not None else None
        if refusal is not None:
            raise refusal


class ValueSetMembership:
    """A carried (or built-in) value set's definition (a core.fhir.engine.definition.Definition), answering membership
    through the request's workspace."""

    def __init__(self, context, workspace, definition):
        self.context, self.workspace, self.definition = context, workspace, definition
        self.resource, self.data, self.url, self.version = \
            definition.resource, definition.data, definition.url, definition.version
        self.memo = {}
        self.loaded = workspace.version_loaded(definition.resource)
        self.includes = [Include(self, part) for part in definition.includes]
        self.excludes = [Include(self, part) for part in definition.excludes]

    def membership_for(self, imported):
        """The membership of a value set an include imports (a Definition or a StoredImport), or None."""
        if imported is None:
            return None
        if isinstance(imported, StoredImport):
            # refuses a loop, as OCL's evaluation finds it
            imports = self.workspace.import_of(self.loaded, imported.row)
            return StoredMembership(self.context, imported.row, imported.url, self.workspace, imports)
        return prepared(self.context, self.workspace, imported)

    @property
    def canonical(self):
        return self.definition.canonical

    # --- what it holds ---
    def matches(self, system, code, version=None):
        """
        Membership of one code (a Membership), worked out once per request for each value set, however many routes
        reach it. With a coding's own version, the includes of its code system that can be at that version are read at
        it, and only they count; when none can, every include counts.
        """
        key = (system, code, version)
        if key not in self.memo:
            self.context.check_time()
            self.memo[key] = self.membership(system, code, version)
        return self.memo[key]

    def includes_for(self, system, version):
        if version and any(include.system == system and include.can_be(version) for include in self.includes):
            return [include for include in self.includes if include.system != system or include.can_be(version)]
        return self.includes

    def membership(self, system, code, version):
        members, unknown, still_open, excluded = {}, {}, False, False
        for include in self.includes_for(system, version):
            found, kept_open, imported_open, taken = include.holds(system, code, version)
            # the same member reached by several routes counts once; through two includes, twice (each with what the
            # value set says of it there)
            members.update((member_key(item), item) for item in found)
            unknown.update((id(item), item) for item in kept_open)
            still_open, excluded = still_open or imported_open, excluded or taken
        members, unknown = self.merged(list(members.values())), list(unknown.values())
        if members:
            return self.after_exclusions(members, unknown)
        if excluded:  # a member the exclusions took away is out, whatever else is open
            return Membership(False, [], unknown)
        return Membership(None if unknown or still_open else False, [], unknown)

    def after_exclusions(self, members, unknown):
        """The Membership of members OCL's exclusions left: open where an exclusion can't say whether it takes each
        away (with the code systems it couldn't read among the unknown), after its filters are checked in each
        member's release."""
        for exclude in self.excludes:
            for member in members:
                exclude.check_filters_at(member)
        remaining = [member for member in members if not any(exclude.may_remove(member) for exclude in self.excludes)]
        if remaining:
            return Membership(True, remaining, unknown)
        unread = unique(resolution for exclude in self.excludes if (resolution := exclude.resolution()) is not None
                        and resolution.provider is None and any(exclude.may_remove(member) for member in members))
        return Membership(None, members, unknown + unread)

    def merged(self, members):
        """With the value set's versionsMatch true, each code of a code system once, in the newest version that has
        it (by the code system's version algorithm)."""
        if self.definition.versions_match != 'true':
            return members
        kept = {}
        for member in members:
            key = (member.system, member.code)
            algorithm = self.context.version_algorithm(member.system)
            if key not in kept or is_newer(member.version or '', kept[key].version or '', algorithm):
                kept[key] = member
        return list(kept.values())

    def left_out(self, member):
        """Whether the value set's own rule compose.inactive false leaves a member found through an import out"""
        if not self.definition.inactive_left_out:
            return False
        if member.provider is not None and member.concept is not None:
            return member.provider.is_inactive(member.concept)
        return bool((member.vs_concept or {}).get('inactive'))

    def systems_for_code(self, code):
        """The code systems in which the value set holds the code (to infer a coding's system). One it includes that
        the request doesn't know stops inference (a 4xx, as the IG has it)."""
        key = ('systems_for_code', code)
        if key not in self.memo:
            self.context.check_time()
            systems = []
            for include in self.includes:
                resolution = include.resolution()
                if resolution is not None and resolution.unknown_system:
                    raise messages.issue('error', 'not-found', 'not-found',
                                         'UNABLE_TO_INFER_CODESYSTEM_UNKNOWN_SYSTEM', system=include.system)
                if include.system:
                    systems.append(include.system)
                for imported in include.imports:
                    if imported is not None:
                        systems += imported.systems_for_code(code)
            self.memo[key] = [system for system in unique(systems) if self.matches(system, code).result]
        return self.memo[key]

    # --- what it reports: its definition's ---
    @property
    def issues(self):
        return self.definition.issues

    @property
    def value_sets(self):
        return self.definition.value_sets

    def reachable(self):
        """This value set's definition and those it imports, however deep (Definition.reachable)."""
        return self.definition.reachable()


class StoredMembership:
    """
    A value set OCL stores (a collection version). Imported by a carried one (`imports`, the importer's
    core.collections.imports.ValueSetImports in the request's `workspace`), it's read as $expand reads it: OCL's
    evaluation of the import, narrowed to the code asked about. Where that reads its stored expansion as it is, or for a
    CodeableConcept's several codings checked against it, the stored expansion is read as the stored $validate-code
    reads it.
    """
    resource, data, issues = None, {}, ()

    def __init__(self, context, collection_version, url, workspace=None, imports=None):  # pylint: disable=too-many-arguments
        self.context, self.collection_version = context, collection_version
        self.workspace, self.imports = workspace, imports
        self.as_stored = imports is None  # whether its stored expansion is read as it is (known once it's evaluated)
        self.provider = StoredValueSet(StoredRepository(collection_version, url), context)
        self.url, self.version = self.provider.url(), self.provider.version()
        self.value_sets = [ValueSetInfo(
            self.url, self.version, value_set_status(collection_version), bool(collection_version.experimental), None)]

    def evaluated(self, code):
        """
        OCL's evaluation of the import, narrowed to the code in the forms OCL may store it in, as $expand reads it
        (ValueSetImports.expansion_of): None where that's its stored expansion as it is, which nothing the request
        brings would change.
        """
        if self.as_stored:
            return None
        with self.workspace.evaluation.narrowed_to(set(stored_forms(code))):
            expansion = self.imports.expansion_of(self.collection_version)
        if self.collection_version.id not in self.imports.reporting_ids:  # read as it is, whatever the code
            self.as_stored = True
            return None
        return expansion

    def matches(self, system, code, version=None):
        expansion = self.evaluated(code)
        if expansion is not None:
            found = self.evaluated_matches(expansion, system, code, version)
            return found if found.result else self.unresolved(expansion, system, code) or found
        from core.fhir.ops.validate_code import member  # pylint: disable=import-outside-toplevel
        found = member(self.collection_version, Coding(system, code, version, None, None),
                       self.context.stored.resolver)
        if not found:
            return Membership(False, [], [])
        concept, release = found
        version = release_of(concept, release)
        if self.context.workspace is not None:  # read as stored: a supplement that would apply is refused
            refuse_on_stored(self.context.workspace, version, system=system)
        provider = StoredCodeSystemProvider(version, self.context.stored.resolver, system, self.context.deadline)
        listed = listed_entry(
            self.listed, system, fhir_code(concept.mnemonic), release, not provider.is_case_sensitive())
        return Membership(True, [Member(system, release, code, provider, provider.own(concept), listed, None)], [])

    @cached_property
    def listed(self):
        """The value set's own entries for the codes it lists (listed_concepts), as a carried one's has them"""
        return listed_concepts(self.collection_version)

    def unresolved(self, expansion, system, code):
        """
        Where the import's evaluation couldn't resolve the code system for one of its own references that could select
        the code, because a version parameter of the request names a version of it that doesn't exist (its recorded
        `parameter`), the answer is open on that version, as a carried include of the code system reports it
        (code_system_resolution, under the request's version rules); else None.
        """
        if not any(entry.get('type') == 'reference.system' and entry.get('parameter') and
                   split_canonical(entry['parameter'])[0] == system and self.could_select(entry, code)
                   for entry in expansion.unresolved_repo_versions or []):
            return None
        resolution = code_system_resolution(self.context, self.workspace, system)
        return Membership(None, [], [resolution]) if resolution.reason == 'unknown-version' else None

    def could_select(self, entry, code):
        """
        Whether a concept reference that an unresolved entry records (its system and version, as stored) could select
        the code: one naming no single code, or naming it (in any case). The reference is the value set's own, or, for
        an entry met through the value sets it imports (`via`), the innermost one's on that route, when the caller may
        view every value set on it.
        """
        version = self.collection_version
        if entry.get('via'):
            ids = entry.get('via_versions') or []
            route = {item.id: item for item in Collection.objects.filter(id__in=ids)}
            if not ids or len(route) != len(set(ids)) or not all(
                    self.workspace.evaluation.can_view(item) for item in route.values()):
                return False
            if not self.collection_version.references.filter(include=True, valueset__contains=[entry['via']]).exists():
                return False  # met through an exclusion's value set only: no member can come of it
            version = route[ids[-1]]
        forms = {form.casefold() for form in stored_forms(code)}
        return any(not named or named.casefold() in forms for named in version.references.filter(
            include=True, reference_type=CONCEPT_REFERENCE_TYPE, system=entry.get('url'),
            version=entry.get('version')).values_list('code', flat=True))

    def evaluated_matches(self, expansion, system, code, version):
        """Membership of the code in the import's evaluation: a member in each release OCL's evaluation selected it in
        (with a coding's own version, only in that one, as the stored expansion is read), read as $expand reads its
        members (core.fhir.workspace.readers: a row without a concept there, such as a reserved code's, is none), with
        the value set's own entry for it, and a supplement that would apply to its release refused, as when the stored
        expansion is read"""
        members = [member._replace(vs_concept=listed_entry(
            self.listed, system, member.row.code, member.version, not member.provider.is_case_sensitive()))
            for member in read_members(self.workspace, self.context.deadline, system,
                                       held_in(self.workspace, expansion, system, code, version))]
        return Membership(bool(members), members, [])

    def systems_for_code(self, code):
        expansion = self.evaluated(code)
        if expansion is not None:  # those the evaluation narrowed to the code holds it in (which matches() settles)
            return unique(row.system for row in self.workspace.member_entries(expansion))
        return self.provider.systems_for_code(code)

    @staticmethod
    def reachable():
        return iter(())


def held_in(workspace, expansion, system, code, version):
    """An evaluation's rows of the code (Workspace.held_entries); with a coding's own version, only those in it (or,
    a wildcard, in a version it matches)"""
    return [row for row in workspace.held_entries(expansion, system, code, version) if not version or (
        row.version == version or (is_wildcard(version) and version_matches(version, row.version)))]


def read_members(workspace, deadline, system, rows):
    """A Member of `system` for each of an evaluation's MemberRows, read as $expand reads its members
    (core.fhir.workspace.readers: a row without a concept there, such as a reserved code's, is none); a supplement
    that would apply to a stored release is refused, as when a stored expansion is read"""
    members = []
    for read in readers_of(workspace, deadline).members(rows):
        refuse_on_stored(workspace, getattr(read.provider, 'repository_version', None), system=system)
        members.append(Member(system, read.version, read.provider.code(read.concept), read.provider, read.concept,
                              None, None, read.row))
    return members


def is_stored(imported):
    """Whether an import is a value set OCL stores, read as OCL's evaluation of the import reads it"""
    return isinstance(imported, StoredMembership) and imported.imports is not None


def member_key(member):
    """What makes two members one: the same code in the same version, from the same include at the same version"""
    source = member.source
    return (member.system, member.version, member.code, id(source.include) if source else None,
            source.at if source else None)


def definitions_of(context, workspace):
    """The request's DefinitionReader (core.fhir.engine.definition), one a workspace"""
    if getattr(workspace, 'definitions', None) is None:
        workspace.definitions = DefinitionReader(context, workspace)
    return workspace.definitions


def prepared(context, workspace, definition):
    """The membership of a carried value set's definition, prepared once a request"""
    memberships = workspace.__dict__.setdefault('memberships', {})
    if definition.key not in memberships:
        memberships[definition.key] = ValueSetMembership(context, workspace, definition)
    return memberships[definition.key]


def membership_of(context, workspace, target):
    """What codes are checked against: a carried (or built-in) value set (a TxResource), or one OCL stores (a
    StoredRepository), through its stored expansion."""
    if isinstance(target, StoredRepository):
        return StoredMembership(context, target.repository_version, target.url)
    return prepared(context, workspace, definitions_of(context, workspace).read(target))


def target_value_set(context, workspace):
    """
    The value set validated against: the inline valueSet, else the one url (and valueSetVersion, else
    default-valueset-version) names, as the workspace resolves it: a carried (or built-in) value set (a TxResource), or
    a StoredRepository for one OCL stores. One that isn't found is a 404.
    """
    params = context.params
    if params.value_set is not None:
        return context.resources.inline_value_set
    url, _, piped = (params.url or '').partition('|')
    version = params.value_set_version or piped or params.default_value_set_versions.get(url) or None
    found = workspace.resolve(Collection, url, version) if url else None
    if found is None:
        raise messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_', http_status=404,
                             value_set=f'{url}|{version}' if version else url)
    return workspace.carried_resource(found) or StoredRepository(found, url, version)
