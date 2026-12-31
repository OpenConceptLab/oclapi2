"""
OCL's stored content as the FHIR layer reads it beside OCL's own evaluation (core.fhir.workspace), through OCL's own
capabilities (the OCL API and FHIR share one implementation of each): a concept of a code system version OCL stores,
as a member of an expansion is written or a coding of one is validated; and a value set OCL stores, which a carried one
imports or a CodeableConcept of several codings is validated against. install() puts them in the engine
(StoredContent's hooks).

- A concept (StoredCodeSystemProvider), as the stored operations (core.fhir.ops) read it: found as $subsumes finds it
  (locate_concept); its display and definition as a CodeSystem read gives them, its names as designations (a retired
  name is withdrawn), inactive and the status retired when it's retired, its property values as a read lists them;
  the code system's canonical, version, name, title, status, language, content and property declarations. It has no
  hierarchy of its own: what an include of it selects is OCL's references' (core.fhir.workspace).
- A stored value set (StoredValueSet): its default stored expansion, one code at a time or walked.
- Walks read lazily, in chunks, in the order a CodeSystem read lists concepts (by id), each code once, within the
  request's time.
"""
import time

from django.conf import settings
from django.db.models import Exists, F, OuterRef, Q

from core.common.constants import HEAD
from core.common.utils import version_matches
from core.common.fhir_helpers import bcp47
from core.collections.models import Expansion
from core.concepts.models import Concept, in_order
from core.fhir.engine import api, messages
from core.fhir.engine.context import StoredContent
from core.fhir.engine.designations import DesignationUse
from core.fhir.engine.resources import is_absolute_url
from core.fhir.load import deadline_in
from core.fhir.ops.concepts import code_q, display_of, fhir_code, locate_concept, system_of
from core.fhir.parameters import Coding, FhirParameters
from core.fhir.properties import declarations, definition_of, property_values, recorded_value, standard_meaning
from core.fhir.search import STATED_CONTENT
from core.sources.models import Source

CHUNK = 500  # the concepts one query of a walk reads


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


class StoredCodeSystemProvider(api.CodeSystemProvider):  # pylint: disable=too-many-public-methods
    """One stored source version (a Source row, released or HEAD), as the engine reads a code system."""

    def __init__(self, version, resolver=None, url=None, deadline=None):
        self.repository_version, self.resolver, self.url = version, resolver, url
        own = deadline_in(settings.FHIR_TX_TIME_LIMIT_MS, time.monotonic())
        self.deadline = own if deadline is None else min(own, deadline)

    def timed(self, concepts):
        """
        The concepts, within the request's time (its deadline, at most FHIR_TX_TIME_LIMIT_MS from when the provider
        was made): a walk that reads many and selects few can't outrun the engine's deadline, which it checks only on
        what it's handed.
        """
        for concept in concepts:
            if time.monotonic() > self.deadline:
                raise messages.issue('error', 'too-costly', 'too-costly', 'too_slow')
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

    def total_count(self):
        """How many codes it holds: its rows' distinct concepts, deleted ones not. It counts them all (0.6 s for a
        LOINC release), so it isn't for answering a request."""
        return self.members().values('versioned_object_id').distinct().count()

    def property_definitions(self):
        return [{key: item.get(key) for key in ('code', 'uri', 'type', 'description')}
                for item in declarations(self.repository_version)]

    # --- its concepts ---
    def members(self):
        """The version's own concepts, retired ones included, deleted ones not: a release's rows; at HEAD, the
        concepts' own rows."""
        version = self.repository_version
        found = Concept.objects.filter(parent_id=version.id, id=F('versioned_object_id')) if version.is_head else \
            version.concepts.all()
        return found.filter(is_active=True)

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
        designations, names = [], in_order(concept.names)
        display = display_of(concept)
        if display:
            designations.append(api.Designation(True, 'active', bcp47(concept.display_locale) or None, None, display,
                                                []))
        # hl7TermMaintInfra#preferredForLanguage, but the display's own, which the engine already treats as one
        shown = (bcp47(concept.display_locale) or None, display)
        designations += [api.Designation(False, 'active', bcp47(name.locale) or '', dict(DesignationUse.DISPLAY),
                                         name.name, []) for name in names
                         if name.locale_preferred and not name.retired and (bcp47(name.locale), name.name) != shown]
        for name in names:
            designations.append(api.Designation(
                False, 'withdrawn' if name.retired else 'active', bcp47(name.locale) or '',
                {'code': name.type} if name.type else None, name.name, []))
        return designations

    def properties(self, concept):
        return property_values(concept, self.repository_version)

    # --- no hierarchy of its own: what an include selects is OCL's references' (core.fhir.workspace) ---
    def roots(self):
        return []

    def children(self, concept):
        return []

    def subsumes(self, ancestor, concept):
        return ancestor.versioned_object_id == concept.versioned_object_id

    def iterate_all(self):
        return self.once(chunked(self.members()))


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
    if 'catalog' not in stored.cache:  # read once a request, however many code systems it names
        stored.cache['catalog'] = {item['url']: item['versions'] for item in code_systems(stored.resolver)}
    listed = stored.cache['catalog']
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


class StoredValueSet:
    """
    A value set OCL stores (a collection version) as the FHIR layer reads one that a carried value set imports, or that
    codings are validated against: its default stored expansion, one code at a time as ValueSet $validate-code reads it
    (core.fhir.ops.validate_code.member), each member through the stored code system provider of the release it's
    reported in. A collection with no stored expansion has no members. Nothing is computed or saved.
    """

    def __init__(self, stored, context):
        self.stored, self.context = stored, context
        self.collection_version, self.resolver = stored.repository_version, context.stored.resolver

    def url(self):
        version = self.collection_version
        return system_of(version, self.stored.url) or version.uri

    def version(self):
        return self.collection_version.version or None

    def status(self):
        version = self.collection_version
        return {'status': value_set_status(version), 'standards_status': None,
                'experimental': bool(version.experimental)}

    def expander(self, active_only=False, language=None, designations=False, served=True):
        """
        Stored $expand's reading of this value set (core.fhir.ops.expand.Expander), with the inputs given. `served`:
        only an expansion that can be served (else stored $expand's 422); otherwise its stored members as they are,
        as membership reads them.
        """
        from core.fhir.ops.expand import Expander, Inputs, stored_expansion  # pylint: disable=import-outside-toplevel
        version = self.collection_version
        expander = Expander.__new__(Expander)
        expander.inputs, expander.value_set, expander.resolver = Inputs(FhirParameters()), version, self.resolver
        expander.inputs.active_only, expander.inputs.filter = active_only, None
        expander.inputs.language, expander.inputs.designations = language, designations
        expander.ignoring_case, expander.lists_details = set(), False  # what with_listed reads, never here
        expander.expansion = stored_expansion(version, self.resolver) if served else \
            Expansion.objects.filter(uri=version.expansion_uri).first()
        return expander

    def holds_system(self, url, version=None):
        """Whether its stored expansion has a member of the code system with this canonical, its repository's or that
        of a release holding it that the caller is shown (one query; any release counts); with `version` (a version or
        a wildcard, as a supplement pins one), a member in a release it names, one with no canonical of its own going by
        its repository's (core.sources.supplements.canonical_of)."""
        if not self.collection_version.expansion_uri:
            return False
        expander = self.expander(served=False)
        if expander.expansion is None:
            return False
        shown = Concept.sources.through.objects.filter(  # (a deleted release is one nobody is shown)
            source_id__in=self.resolver.viewable_rows(Source).filter(is_active=True).values('id'))
        named = Q(source__canonical_url=url)
        if version:
            unnamed = Q(source__canonical_url__isnull=True) | Q(source__canonical_url='')
            links = shown.filter(named | (unnamed & Q(concept__parent__canonical_url=url))).exclude(
                source__version=HEAD)
            members = expander.members()
            # a versioned-object member no live release holds is reported in one that holds another of its versions
            roots = members.filter(id=F('versioned_object_id')).exclude(
                Exists(shown.filter(source__released=True, source__retired=False, concept_id=OuterRef('id')).exclude(
                    source__version=HEAD)))
            return any(version_matches(version, release) for held in (
                links.filter(concept_id__in=members.values('id')),
                links.filter(concept__versioned_object_id__in=roots.values('id'), concept__is_active=True))
                       for release in held.values_list('source__version', flat=True).distinct())
        return expander.members().filter(
            Q(parent__canonical_url=url) | Exists(shown.filter(named, concept_id=OuterRef('id')))).exists()

    def systems_for_code(self, code):
        """The code systems of its members with this code, named as its stored expansion names them (the release
        each member is reported in)."""
        if not self.collection_version.expansion_uri:
            return []
        expander = self.expander(served=False)
        if expander.expansion is None:
            return []
        ids = list(expander.members().filter(code_q('mnemonic', code)).order_by('id').values_list('id', flat=True))
        return list(dict.fromkeys(member['system'] for member in expander.page(ids)))

    def members(self, system, code, version=None):
        """The member with this code in this code system, read through the provider of the release it's reported in
        (else its repository's HEAD), with that release's version as the stored expansion reports it (None for one
        only HEAD holds)."""
        from core.fhir.ops.validate_code import member  # pylint: disable=import-outside-toplevel
        found = member(self.collection_version, Coding(system, code, version, None, None), self.resolver)
        if not found:
            return []
        concept, release = found
        provider = StoredCodeSystemProvider(release_of(concept, release), self.resolver, system, self.context.deadline)
        return [(provider, provider.own(concept), release)]


def expansion_entry(member):
    """A stored $expand member (core.fhir.ops.expand) as an expansion.contains entry, its names as designations."""
    entry = {key: value for key, value in member.items() if key != 'designations' and value is not None}
    designations = [{key: value for key, value in item.items() if value is not None}
                    for item in member.get('designations') or []]
    return {**entry, **({'designation': designations} if designations else {})}


def stored_code_system_provider(version, resolver, url, deadline=None):
    """
    The provider of a stored code system the engine names, bounded by the request's deadline, or None, which leaves it
    to the stored path: a supplement (which is never a code system to validate in or expand), and one named by its OCL
    path, which the stored path accepts and the engine takes for a relative url.
    """
    if version.is_supplement or not is_absolute_url(url):
        return None
    return StoredCodeSystemProvider(version, resolver, url, deadline)


def install():
    """The engine reads stored code systems and value sets through this module."""
    StoredContent.code_system_provider = stored_code_system_provider
    StoredContent.code_system_versions = code_system_versions
    StoredContent.value_set_provider = StoredValueSet


install()
