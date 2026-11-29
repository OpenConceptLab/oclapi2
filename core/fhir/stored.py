"""
A code system version OCL stores, as the request-scoped engine reads one (core.fhir.engine.api.CodeSystemProvider), so
an engine operation can use stored content: a tx-resource ValueSet that includes CIEL, or a CodeableConcept of several
codings validated against a stored code system. install() puts it in the engine (StoredContent.code_system_provider and
StoredContent.code_system_versions).

It answers what the stored operations (core.fhir.ops) answer for the same content:
- The code system: its canonical (else its repository's, else the url it was named by), version, name, title, status
  (as a read gives it), language, content (supplement, or the content mode it was saved with, else complete),
  versionNeeded, and its property declarations (core.fhir.properties).
- A code is found as $subsumes finds it (locate_concept: the version's own concept, retired ones included, as FHIR
  spells the code or percent-encoded; in a source that says it isn't case-sensitive, in upper or lower case too, each
  an index lookup). One that doesn't say is matched exactly, as OCL's own operations match it.
- A concept: its display and definition as a CodeSystem read gives them, its names as designations (a retired name is
  withdrawn), inactive and the status retired when it's retired, its property values as a read lists them.
- The hierarchy is the one a version's children and parents show (core.fhir.hierarchy, as $lookup and $subsumes read
  it): parents and children, roots, and subsumption by the walk up.
- Filters, for membership: on the concept or code (=, in, not-in, regex, is-a, descendent-of, is-not-a, child-of),
  on inactive and status, and on the properties the code system declares (=, in, not-in, exists, regex), but those
  that are its hierarchy. Anything else is FilterNotSupported, which the engine answers as a filter it doesn't
  understand; a regex on the code RE2 can't run is a FilterError, as for a code system the request carries.
- Walks (roots, children, every concept, a filter's members) read lazily, in chunks, in the order a CodeSystem read
  lists concepts (by id): the engine bounds
  what it reads (FHIR_TX_EXPANSION_LIMIT, its deadline), so the provider never refuses a large code system itself.
  A $subsumes-style test whose walk up is cut at FHIR_SUBSUMES_HIERARCHY_LIMIT is too costly rather than a guess.
"""
import time
from collections import deque
import itertools

from django.conf import settings
from django.db.models import Exists, Min, OuterRef

from core.common.fhir_helpers import bcp47
from core.concepts.models import Concept, HierarchicalConcepts
from core.fhir import hierarchy
from core.fhir.constants import SUBSUMPTION_TOO_COSTLY
from core.fhir.engine import api
from core.fhir.engine.api import FilterError
from core.fhir.engine.codesystem import RegexError, compile_regex
from core.fhir.engine.context import StoredContent
from core.fhir.engine.designations import DesignationUse
from core.fhir.engine.outcome import Issue
from core.fhir.engine.resources import TxResource
from core.fhir.engine.validate import ValueSetChecker, is_absolute_url, language, list_displays_from_code_system
from core.fhir.ops.concepts import code_q, display_of, fhir_code, locate_concept, stored_codes, system_of
from core.fhir.parameters import Coding, FhirParameters
from core.fhir.properties import (
    RELATIONS, declarations, definition_of, property_values, recorded_value, standard_meaning)
from core.fhir.search import STATED_CONTENT
from core.sources.models import Source

CHUNK = 500  # the concepts one query of a walk reads
CONCEPT_OPS = ('=', 'in', 'not-in', 'regex', 'is-a', 'descendent-of', 'is-not-a', 'child-of')
PROPERTY_OPS = ('=', 'in', 'not-in', 'exists', 'regex')
KNOWN_PROPERTIES = ('inactive', 'status')


def with_names(queryset):
    """Concepts read with their repository and names, as a provider hands them out."""
    return queryset.select_related('parent').prefetch_related('names')


def chunked(queryset, descending=False):
    """
    A queryset's rows in the order a CodeSystem read lists concepts (by id, or the reverse), read CHUNK at a time after
    the last one read, with their names and repository.
    """
    queryset = with_names(queryset).order_by('-id' if descending else 'id')
    last = None
    while True:
        after = {'id__lt' if descending else 'id__gt': last} if last else {}
        rows = list(queryset.filter(**after)[:CHUNK])
        yield from rows
        if len(rows) < CHUNK:
            return
        last = rows[-1].id


class Concepts:
    """
    Concepts a provider hands the engine (roots, children, parents): a sequence read lazily, as the engine reads one
    (iterated, reversed, counted, indexed), each read by queries of at most CHUNK rows, never all at once, each code
    once (a release can hold two rows of one).
    """

    def __init__(self, provider, queryset):
        self.provider = provider
        # one row per code, the lowest id, as locate() finds it: the same whichever way the sequence is read (one
        # grouped subquery, not one per row)
        self.queryset = queryset.filter(id__in=queryset.order_by().values('versioned_object_id').annotate(
            first=Min('id')).values('first'))
        self._count = None

    def __iter__(self):
        return self.provider.once(chunked(self.queryset))

    def __reversed__(self):
        return self.provider.once(chunked(self.queryset, True))

    def __len__(self):
        if self._count is None:
            self._count = self.queryset.count()
        return self._count

    def __bool__(self):
        return self.queryset.exists()

    def __getitem__(self, index):
        if isinstance(index, slice):
            return list(self)[index]
        if index < 0:
            index += len(self)
            if index < 0:
                raise IndexError(index)
        found = list(with_names(self.queryset).order_by('id')[index:index + 1])
        if not found:
            raise IndexError(index)
        return self.provider.own(found[0])


def text(value):
    """A property value as a filter compares it: a Coding by its code, a boolean as true or false, else as text."""
    if isinstance(value, dict):
        return value.get('code') or ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def regex_of(value):
    """A filter's regex, compiled by RE2; one it can't run is a FilterError."""
    try:
        return compile_regex(value)
    except RegexError as error:
        raise FilterError(f"The regex '{value}' could not be executed: {error}") from error


def value_test(op, value, values_of):
    """A property filter's test over the values (text) values_of(concept) gives, as the engine's in-memory code
    systems test theirs: exists true/false, a regex on the whole value (one RE2 can't run is a FilterError), =, in and
    not-in (a concept with none is in not-in)."""
    if op == 'exists':
        wanted = {'true': True, 'false': False}.get(value)
        return lambda concept: wanted is not None and bool(values_of(concept)) == wanted
    if op == 'regex':
        regex = regex_of(value)
        return lambda concept: any(regex.fullmatch(item) for item in values_of(concept))
    listed = {value} if op == '=' else {item.strip() for item in value.split(',')}
    if op == 'not-in':
        return lambda concept: not listed.intersection(values_of(concept))
    return lambda concept: bool(listed.intersection(values_of(concept)))


class Selection(api.ConceptSet):
    """The concepts of a stored code system a test picks: tested one at a time, or walked over `candidates`."""

    def __init__(self, provider, test, candidates=None):
        self.provider, self.test, self.candidates = provider, test, candidates

    def __contains__(self, concept):
        return self.provider.holds(concept) and bool(self.test(concept))

    def __iter__(self):
        candidates = self.candidates() if self.candidates else self.provider.iterate_all()
        return (concept for concept in self.provider.once(candidates) if self.test(concept))


class StoredCodeSystemProvider(api.CodeSystemProvider):  # pylint: disable=too-many-public-methods
    """One stored source version (a Source row, released or HEAD), as the engine reads a code system."""

    def __init__(self, version, resolver=None, url=None):
        self.repository_version, self.resolver, self.url = version, resolver, url
        self._has_parents = None
        self.deadline = time.monotonic() + settings.FHIR_TX_TIME_LIMIT_MS / 1000

    def timed(self, concepts):
        """
        The concepts, within the request's time (FHIR_TX_TIME_LIMIT_MS from when the provider was made): a walk that
        reads many and selects few can't outrun the engine's deadline, which it checks only on what it's handed.
        """
        for concept in concepts:
            if time.monotonic() > self.deadline:
                raise Issue('error', 'too-costly', None, None,
                            'The operation took too long to process and was stopped.', 'too-costly').outcome(422)
            yield concept

    def once(self, concepts):
        """The concepts, timed, each code once, as this provider's handles."""
        seen = set()
        for concept in self.timed(concepts):
            if concept.versioned_object_id not in seen:
                seen.add(concept.versioned_object_id)
                yield self.own(concept)

    # --- the code system ---
    def system(self):
        """The url it was named by when that's one of its canonicals (a release's, or its repository's); else its
        canonical, as the stored operations name it."""
        version = self.repository_version
        if self.url and self.url in {version.canonical_url, version.repository_canonical_url} - {None, ''}:
            return self.url
        return system_of(version, self.url)

    def version(self):
        return self.repository_version.version or None

    def name(self):
        return self.repository_version.name or self.system()

    def title(self):
        return self.repository_version.full_name or None

    def status(self):
        version = self.repository_version
        return {'status': value_set_status(version), 'standards_status': '', 'experimental': bool(version.experimental)}

    def content_mode(self):
        version = self.repository_version
        if version.is_supplement:
            return 'supplement'
        return version.content_type if version.content_type in STATED_CONTENT else 'complete'

    def default_language(self):
        return bcp47(self.repository_version.default_locale) or None

    def is_case_sensitive(self):
        """False only when the source says so; OCL matches the codes of one that doesn't say exactly."""
        return self.repository_version.case_sensitive is not False

    def version_needed(self):
        return bool(self.repository_version.version_needed)

    def has_parents(self):
        """Whether any of its concepts links to a parent (by whichever row of it, as hierarchy.related reads them)."""
        if self._has_parents is None:
            self._has_parents = HierarchicalConcepts.objects.filter(child__sources=self.repository_version).exists()
        return self._has_parents

    def total_count(self):
        """How many codes it holds: its rows' distinct concepts, deleted ones not."""
        return self.members().values('versioned_object_id').distinct().count()

    def property_definitions(self):
        return [{key: item.get(key) for key in ('code', 'uri', 'type', 'description')}
                for item in declarations(self.repository_version)]

    # --- its concepts ---
    def members(self):
        """The version's own concepts, retired ones included, deleted ones not (as the hierarchy holds them)."""
        return hierarchy.held(self.repository_version)

    def holds(self, concept):
        """Whether a handle is one of this version's concepts (every handle this provider hands out is)."""
        return isinstance(concept, Concept) and getattr(concept, 'provider_version_id', None) == \
            self.repository_version.id

    def own(self, concept):
        if concept is not None:
            concept.provider_version_id = self.repository_version.id
        return concept

    def locate(self, code):
        """The concept with the code, as $subsumes finds it (locate_concept)."""
        if not isinstance(code, str) or not code:
            return None
        return self.own(locate_concept(self.repository_version, code))

    def code(self, concept):
        return fhir_code(concept.mnemonic)

    def display(self, concept, languages=None):
        return display_of(concept)

    def definition(self, concept):
        return definition_of(concept)

    def is_inactive(self, concept):
        return bool(concept.retired)

    def status_code(self):
        """The code of the source's own standard status property (a status alias), or None."""
        return next((item.get('code') for item in self.repository_version.properties or []
                     if standard_meaning(item) == 'status'), None)

    def get_status(self, concept):
        """retired, else a status the source's own status property stores (deprecated), else None."""
        status = recorded_value(concept, 'status', self.status_code())
        return None if status == 'active' else status

    def is_deprecated(self, concept):
        return self.get_status(concept) == 'deprecated'

    def designations(self, concept):
        """
        Its display (in the language of the name it is); then its preferred name in each language as the
        preferred-for-language designation, so the engine picks it for that language before other names, as the
        stored operations do; then each of its names in its own language, with its OCL name type as its use.
        """
        designations = []
        display = display_of(concept)
        if display:
            designations.append(api.Designation(True, 'active', bcp47(concept.display_locale) or None, None, display,
                                                []))
        # hl7TermMaintInfra#preferredForLanguage, but the display's own, which the engine already treats as one
        shown = (bcp47(concept.display_locale) or None, display)
        designations += [api.Designation(False, 'active', bcp47(name.locale) or '', dict(DesignationUse.DISPLAY),
                                         name.name, []) for name in concept.names.all()
                         if name.locale_preferred and not name.retired and (bcp47(name.locale), name.name) != shown]
        for name in concept.names.all():
            designations.append(api.Designation(
                False, 'withdrawn' if name.retired else 'active', bcp47(name.locale) or '',
                {'code': name.type} if name.type else None, name.name, []))
        return designations

    def properties(self, concept):
        return property_values(concept, self.repository_version)

    # --- the hierarchy ---
    def related(self, concept, relation):
        return Concepts(self, hierarchy.related_queryset(concept, self.repository_version, relation))

    def roots(self):
        """
        The concepts with no parent in the version, by the hierarchy's own rows and links: none of the concept's rows
        links to a concept the version holds.
        """
        version = self.repository_version
        parented = HierarchicalConcepts.objects.filter(
            child__in=hierarchy.rows(version), child__versioned_object_id=OuterRef('versioned_object_id'),
            parent__versioned_object_id__in=hierarchy.held(version).values('versioned_object_id'))
        return Concepts(self, self.members().filter(~Exists(parented)))

    def children(self, concept):
        return self.related(concept, RELATIONS['child'])

    def parents(self, concept):
        return self.related(concept, RELATIONS['parent'])

    def subsumes(self, ancestor, concept):
        if ancestor.versioned_object_id == concept.versioned_object_id:
            return True
        found, cut = hierarchy.ancestors(concept, self.repository_version)
        if ancestor.versioned_object_id in found:
            return True
        if cut:
            raise Issue('error', 'too-costly', None, None, SUBSUMPTION_TOO_COSTLY, 'too-costly').outcome(422)
        return False

    def iterate_all(self):
        return iter(Concepts(self, self.members()))

    def descendants(self, root):
        """The concepts below one, however far, each once (a breadth-first walk of children())."""
        seen, pending = {root.versioned_object_id}, deque([root])
        while pending:
            for child in self.children(pending.popleft()):
                if child.versioned_object_id not in seen:
                    seen.add(child.versioned_object_id)
                    pending.append(child)
                    yield child

    # --- filters ---
    def filter(self, prop, op, value):
        if not value or not isinstance(value, str):
            raise api.FilterNotSupported(prop, op, value)
        declared = {item.get('code'): item for item in declarations(self.repository_version)}
        meaning = standard_meaning(declared.get(prop, {'code': prop}))
        if meaning in KNOWN_PROPERTIES and op in PROPERTY_OPS:  # under its own code or one the version declares
            return Selection(self, value_test(op, value, lambda concept: [
                text(recorded_value(concept, meaning, self.status_code() if meaning == 'status' else None))]))
        if prop in declared and op in PROPERTY_OPS and meaning not in RELATIONS:
            return Selection(self, value_test(op, value, lambda concept: [
                text(item[next(key for key in item if key.startswith('value'))])
                for item in property_values(concept, self.repository_version, {prop})]))
        if prop in ('concept', 'code') and op in CONCEPT_OPS:
            return self.concept_filter(op, value)
        raise api.FilterNotSupported(prop, op, value)

    def listed(self, codes):
        """The versioned object ids of the codes, found as locate() finds them, in one query however many."""
        variants = codes if self.is_case_sensitive() else [
            variant for code in codes for variant in (code, code.upper(), code.lower())]
        forms = {form for variant in variants for form in stored_codes(variant)}
        if not self.is_case_sensitive():  # a stored code's escapes may be in either case (%2B, %2b)
            forms |= {form.lower() for form in forms} | {form.upper() for form in forms}
        return set(self.members().filter(mnemonic__in=forms).values_list('versioned_object_id', flat=True))

    def concept_filter(self, op, value):  # pylint: disable=too-many-return-statements
        """A filter on the concept itself: its code (=, in, not-in, regex), or its place in the hierarchy."""
        if op == 'regex':
            regex = regex_of(value)
            return Selection(self, lambda concept: regex.fullmatch(fhir_code(concept.mnemonic)))
        if op in ('=', 'in', 'not-in'):
            codes = [value] if op == '=' else [code.strip() for code in value.split(',') if code.strip()]
            listed = self.listed(codes)
            if op == 'not-in':
                return Selection(self, lambda concept: concept.versioned_object_id not in listed)
            return Selection(self, lambda concept: concept.versioned_object_id in listed, lambda: iter(
                Concepts(self, self.members().filter(versioned_object_id__in=listed))))
        root = self.locate(value)
        if root is None:  # a code it doesn't have: only is-not-a selects anything, and it selects everything
            return Selection(self, (lambda _concept: True) if op == 'is-not-a' else (lambda _concept: False),
                             None if op == 'is-not-a' else lambda: iter(()))
        if op == 'child-of':
            return Selection(self, lambda concept: concept.versioned_object_id != root.versioned_object_id and any(
                parent.versioned_object_id == root.versioned_object_id for parent in self.parents(concept)),
                lambda: self.children(root))
        if op == 'is-not-a':
            return Selection(self, lambda concept: not self.subsumes(root, concept))
        if op == 'is-a':
            return Selection(self, lambda concept: self.subsumes(root, concept),
                             lambda: itertools.chain([root], self.descendants(root)))
        return Selection(self, lambda concept: concept.versioned_object_id != root.versioned_object_id and
                         self.subsumes(root, concept), lambda: self.descendants(root))


def code_system_versions(stored, url):
    """
    The versions of the stored code system a url names, as the engine lists them: those the resolver serves under it,
    as TerminologyCapabilities lists them (core.fhir.capabilities.code_systems: the repository the url resolves to,
    then the other repositories it serves a version of by name, with the URL registry's rules), newest first.
    """
    from core.fhir.capabilities import code_systems  # pylint: disable=import-outside-toplevel
    found = stored.resolve('CodeSystem', url, None) if url else None
    if found is None:
        return []
    listed = {item['url']: item['versions'] for item in code_systems(stored.resolver)}
    # the url as named, else as the resolver served it: its repository's canonical, then its release's
    names = [url, found.repository_canonical_url, found.canonical_url]
    return next((listed[name] for name in names if name and name in listed), [])


def release_of(concept, version):
    """The source version a member is reported in (`version`), else its repository's HEAD."""
    head = concept.parent
    found = Source.objects.filter(
        mnemonic=head.mnemonic, organization_id=head.organization_id, user_id=head.user_id, version=version,
        is_active=True).first() if version else None
    return found or head


def value_set_status(version):
    """A repository version's status, as a read gives it: retired, active (released) or draft."""
    return 'retired' if version.retired else 'active' if version.released else 'draft'


class StoredValueSetChecker(ValueSetChecker):
    """
    A value set OCL stores (a collection version) as the engine checks one: membership is its default stored
    expansion, one code at a time, as ValueSet $validate-code reads it (core.fhir.ops.validate_code.member), and what
    the engine's checker says of a member comes from the stored code system provider. Everything else, a CodeableConcept
    of several codings among it, is the engine's checker's. A collection with no stored expansion has no members.
    """

    def __init__(self, stored, context, params):
        version = stored.repository_version
        self.collection_version, self.resolver = version, context.stored.resolver
        super().__init__(context, TxResource({
            'resourceType': 'ValueSet', 'url': system_of(version, stored.url) or version.uri,
            'version': version.version, 'status': value_set_status(version)}), params)

    def prepare(self, chain=()):
        """Nothing: a stored value set imports nothing the engine has to prepare."""

    def systems_for_code(self, code, scratch):
        """The code systems of the members with this code (to infer a coding's system)."""
        from core.fhir.ops.expand import code_system  # pylint: disable=import-outside-toplevel
        systems = []
        for canonical_url, uri in self.members().filter(code_q('mnemonic', code)).values_list(
                'parent__canonical_url', 'parent__uri').distinct():
            system = code_system(canonical_url, uri)[0]
            if system not in systems:
                systems.append(system)
        return systems

    def members(self):
        """Its stored expansion's concepts of code systems the caller is shown, not deleted."""
        if not self.collection_version.expansion_uri:
            return Concept.objects.none()
        return Concept.objects.filter(
            Exists(self.resolver.viewable_rows(Source).filter(id=OuterRef('parent_id'))),
            expansion_set__uri=self.collection_version.expansion_uri, is_active=True)

    def check(  # pylint: disable=too-many-arguments,too-many-locals
            self, path, system, version, code, displays, unknown_systems, ver, inactive, normal_form, vstatus, cause,
            op, vcc, content_mode, implied_system, msgs, def_lang, display=None):
        """Whether the code is a member: a coding without a system is the engine's to infer first."""
        if not system:
            result = super().check(path, system, version, code, displays, unknown_systems, ver, inactive,
                                   normal_form, vstatus, cause, op, vcc, content_mode, implied_system, msgs, def_lang,
                                   display)
            if not implied_system.value:
                return result
            system = implied_system.value
        return self.check_in_expansion(path, system, version, code, displays, unknown_systems, ver, inactive, vstatus,
                                       op, content_mode, msgs, def_lang)

    def check_in_expansion(  # pylint: disable=too-many-arguments,too-many-locals
            self, path, system, version, code, displays, unknown_systems, ver, inactive, vstatus, op, content_mode,
            msgs, def_lang):
        from core.fhir.ops.validate_code import member  # pylint: disable=import-outside-toplevel
        found = member(self.collection_version, Coding(system, code, version, None, None), self.resolver)
        if not found:
            return False
        concept, release = found
        provider = StoredCodeSystemProvider(release_of(concept, release), self.resolver, system)
        concept = provider.own(concept)
        def_lang.value = language(provider.default_language())
        ver.value, content_mode.value = release, provider.content_mode()
        self.note_inactive(inactive, vstatus, provider, concept, path, code)
        list_displays_from_code_system(displays, provider, concept)
        return True


def expansion_entry(member):
    """A stored $expand member (core.fhir.ops.expand) as an expansion.contains entry, its names as designations."""
    entry = {key: value for key, value in member.items() if key != 'designations' and value is not None}
    designations = [{key: value for key, value in item.items() if value is not None}
                    for item in member.get('designations') or []]
    return {**entry, **({'designation': designations} if designations else {})}


def stored_value_set_expansion(stored, context, params, limit):  # pylint: disable=unused-argument
    """
    The stored expansion of a value set an engine value set imports, as an R5-shaped ValueSet: its members as stored
    $expand lists them (core.fhir.ops.expand: the caller's, in their order, each with its system, version, code,
    display and inactive), with the activeOnly, filter, display language and includeDesignations the engine passes,
    as stored $expand applies them (the engine filters an import's codes itself), at most `limit`,
    too costly past it. One with no stored expansion is the stored $expand's 422; nothing is computed or saved.
    """
    from core.fhir.ops.expand import Expander, Inputs, stored_expansion  # pylint: disable=import-outside-toplevel
    version, resolver = stored.repository_version, context.stored.resolver
    expander = Expander.__new__(Expander)
    expander.inputs, expander.value_set, expander.resolver = Inputs(FhirParameters()), version, resolver
    expander.inputs.active_only, expander.inputs.filter = bool(params.active_only), params.filter or None
    languages = params.working_languages()
    expander.inputs.language = next((str(language.code) for language in getattr(languages, 'languages', [])
                                     if language.code and language.code != '*'), None)
    expander.inputs.designations = bool(params.include_designations)
    expander.expansion = stored_expansion(version, resolver.user)
    ids = list(expander.matching().order_by('id').values_list('id', flat=True)[:limit + 1])
    if len(ids) > limit:
        raise Issue('error', 'too-costly', None, None, f'The value set {version.uri} has more than {limit:,} codes, '
                    'too many to include', 'too-costly').outcome(422)
    contains = [expansion_entry(member) for member in expander.page(ids)]
    return {'resourceType': 'ValueSet', 'url': system_of(version, stored.url) or version.uri,
            'version': version.version, 'status': value_set_status(version), 'expansion': {'contains': contains}}


def stored_code_system_provider(version, resolver, url):
    """
    The provider of a stored code system the engine names, or None, which leaves it to the stored path: a supplement
    (which is never a code system to validate in or expand), and one named by its OCL path, which the stored path
    accepts and the engine takes for a relative url.
    """
    if version.is_supplement or not is_absolute_url(url):
        return None
    return StoredCodeSystemProvider(version, resolver, url)


def install():
    """The engine reads stored code systems and value sets through this module."""
    StoredContent.code_system_provider = stored_code_system_provider
    StoredContent.code_system_versions = code_system_versions
    StoredContent.value_set_checker = StoredValueSetChecker
    StoredContent.value_set_expansion = stored_value_set_expansion


install()
