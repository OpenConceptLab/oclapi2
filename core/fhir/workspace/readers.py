"""
One reader for the members of an OCL expansion, carried or stored, for the FHIR layer to write them ($expand's codes,
$validate-code's display and status): each member's code system as a CodeSystemProvider (core.fhir.engine.api), and
its concept there.

- A member of a code system the request carries (or a FHIR built-in), loaded in the request's workspace
  (core.fhir.workspace), is read from the CodeSystem resource beside the version it's loaded as
  (core.fhir.engine.codesystem.InMemoryCodeSystem): OCL's rows say it's a member, and the resource says what OCL's
  model doesn't hold (a designation's use system and extensions, typed property values, the concept's extensions).
- A member of a code system OCL stores is read from its row, in the source version it's a member in
  (core.fhir.stored.StoredCodeSystemProvider), as the stored operations read it; one query reads the rows of all of
  them, with their names.
- With the supplements that apply to a code system version (ExpansionEvaluation.supplements_for), or reserved code
  spaces, its provider presents OCL's merged concept (core.fhir.engine.supplemented.SupplementedCodeSystem), merged
  for all of a request's members at once, and a member in a reserved code space that no concept defines (a MemberRow
  with `reserved`) as its ReservedConcept. On a code system OCL stores, a supplement isn't supported yet: it's
  refused, never ignored.

Each source version has one provider a request: readers_of(workspace) is the workspace's Readers.

    readers = readers_of(workspace, deadline)
    for member in readers.members(workspace.member_entries(expansion)):
        member.provider.display(member.concept)
"""
from collections import namedtuple

from core.concepts.models import Concept
from core.fhir.engine.codesystem import InMemoryCodeSystem
from core.fhir.engine.supplemented import ReservedConcept, SupplementedCodeSystem, refuse_on_stored
from core.fhir.stored import StoredCodeSystemProvider, with_names
from core.sources.models import Source
from core.sources.reserved_codes import code_spaces, locate as locate_reserved

# A member as the FHIR layer reads it: its code system, version and code (as core.fhir.workspace.MemberRow gives
# them), the provider of its source version, its concept there (the provider's handle), and its MemberRow
Member = namedtuple('Member', 'system version code provider concept row')


class Readers:
    """The providers of one request's members: `workspace` is open; `deadline`, the request's (time.monotonic()),
    bounds what a stored provider reads."""

    def __init__(self, workspace, deadline=None):
        self.workspace, self.deadline = workspace, deadline
        self.providers = {}  # source version id: its provider
        self.versions = {}  # source version id: the source version
        self.merged = {}  # (source version id, code): its MergedConcept (None when it has no row)
        self.carried_supplements = {}  # supplement version id: the provider of its carried resource

    def provider(self, source_version_id, url=None, row=None):
        """The provider of a source version: of the resource it's loaded from when the request carries it, else of the
        stored version (`row`, when it's been read), named by `url`; with the supplements that apply to it."""
        if source_version_id not in self.providers:
            resource = self.workspace.carried.get((Source, source_version_id))
            if resource is not None:
                provider = InMemoryCodeSystem(resource)
                version = self.workspace.loaded.get(id(resource)) or self.workspace.loaded_data.get(
                    id(resource.data)) or Source.objects.get(id=source_version_id)
            else:
                version = row or Source.objects.get(id=source_version_id)
                provider = StoredCodeSystemProvider(version, self.workspace.resolver, url, self.deadline)
            self.versions[source_version_id] = version
            self.providers[source_version_id] = self.supplemented(provider, version)
        return self.providers[source_version_id]

    def versions_of(self, providers):
        """The source versions of these providers (made here)"""
        held = {id(provider) for provider in providers}
        return [self.versions[key] for key, provider in self.providers.items() if id(provider) in held]

    def supplemented(self, provider, version):
        """The provider with the supplements that apply to its version and its reserved code spaces, if any
        (SupplementedCodeSystem); a supplement is refused on a code system OCL stores, which OCL doesn't present
        supplemented yet."""
        if isinstance(provider, StoredCodeSystemProvider):
            refuse_on_stored(self.workspace, version, system=provider.system())
            return provider
        # named, declared by the value set answered for, and the global ones the request carries
        uses = self.workspace.evaluation.supplements_for(version, self.workspace.declaring)
        reserves = bool(code_spaces(version))
        if not uses and not reserves:
            return provider
        return SupplementedCodeSystem(
            provider, uses, lambda concept: self.merged_of(version, provider, concept), self.carried_supplement,
            (lambda code: locate_reserved(version, code, uses)) if reserves else None)

    def carried_supplement(self, use):
        """The provider of the resource a supplement version is loaded from, None when OCL stores it"""
        if use.version.id not in self.carried_supplements:
            resource = self.workspace.carried_resource(use.version)
            self.carried_supplements[use.version.id] = InMemoryCodeSystem(resource) if resource is not None else None
        return self.carried_supplements[use.version.id]

    def merged_of(self, version, provider, concept):
        """A concept's MergedConcept in a source version with the supplements that apply to it, merged once"""
        key = (version.id, provider.code(concept))
        if key not in self.merged:
            self.merge(version, [found] if (found := self.locate(version, key[1])) is not None else [])
            self.merged.setdefault(key, None)
        return self.merged[key]

    def merge(self, version, rows):
        """OCL's merge of a source version's concept rows with the supplements that apply to it, kept by code"""
        merged = self.workspace.evaluation.merged(version, rows, self.workspace.declaring)
        self.merged.update(((version.id, row.mnemonic), merged.get(row.id)) for row in rows)

    @staticmethod
    def locate(version, code):
        """The row of a code in a version loaded from a carried code system, which holds each code as written: by the
        code itself (locate_carried matches its case)"""
        if not isinstance(code, str) or not code or '\x00' in code:  # (no code OCL holds has a NUL)
            return None
        return Concept.objects.filter(sources=version, is_active=True, mnemonic=code).select_related(
            'parent').prefetch_related('names').order_by('id').first()

    @staticmethod
    def locate_carried(version, provider, code):
        """
        The row of a code in a version loaded from a carried code system (its provider, the resource's reader): as
        written; else, in one that isn't case-sensitive, the code the resource matches ignoring case, as Unicode folds
        case (Straße is STRASSE), which a database comparison of case doesn't.
        """
        found = Readers.locate(version, code)
        if found is None and isinstance(code, str) and code and not provider.is_case_sensitive():
            concept = provider.locate(code)
            if concept is not None and provider.code(concept) != code:
                found = Readers.locate(version, provider.code(concept))
        return found

    @staticmethod
    def held_carried(version, provider, codes):
        """Those of these codes locate_carried finds a row for, in one query."""
        spelled = {}  # each code: as written and, in one that isn't case-sensitive, as the resource spells it
        for code in {code for code in codes if isinstance(code, str) and code and '\x00' not in code}:
            concept = provider.locate(code)
            if concept is not None:
                spelled[code] = {code, provider.code(concept)}
        held = set(Concept.objects.filter(
            sources=version, is_active=True, mnemonic__in=set().union(*spelled.values())).values_list(
                'mnemonic', flat=True)) if spelled else set()
        return {code for code, spellings in spelled.items() if spellings & held}

    def members(self, rows):
        """A Member for each MemberRow whose concept its provider finds, in order. A code in a reserved code space that
        no concept defines (a MemberRow with `reserved`) is its provider's ReservedConcept, when it presents them."""
        stored = [row for row in rows if not row.carried and row.reserved is None]
        concepts = {concept.id: concept for concept in with_names(Concept.objects.filter(
            id__in={row.concept_id for row in stored}))} if stored else {}
        versions = {version.id: version for version in Source.objects.filter(
            id__in={row.source_version_id for row in stored} - set(self.providers))} if stored else {}
        found = []
        for row in rows:
            provider = self.provider(row.source_version_id, row.system, versions.get(row.source_version_id))
            if row.reserved is not None:  # as the value set answered for has it (its supplements), not an import
                concept = (provider.reserved(row.code) or ReservedConcept(row.reserved)) if isinstance(
                    provider, SupplementedCodeSystem) else None
            else:
                concept = provider.locate(row.code) if row.carried else provider.own(concepts.get(row.concept_id))
            if concept is not None:
                found.append(Member(row.system, row.version, row.code, provider, concept, row))
        self.merge_members(found)
        return found

    def merge_members(self, members):
        """The merged concepts of the members whose code system has supplements, one merge a source version"""
        by_version = {}
        for member in members:
            if isinstance(member.provider, SupplementedCodeSystem) and member.row.concept_id is not None and \
                    (member.row.source_version_id, member.row.code) not in self.merged:
                by_version.setdefault(member.row.source_version_id, []).append(member.row.concept_id)
        for version_id, ids in by_version.items():
            version = Source.objects.get(id=version_id)
            self.merge(version, list(Concept.objects.filter(id__in=ids).prefetch_related('names', 'descriptions')))


def readers_of(workspace, deadline=None):
    """The workspace's Readers, made the first time it's asked for (`deadline`, the request's, bounds stored reads)"""
    if getattr(workspace, 'readers', None) is None:
        workspace.readers = Readers(workspace, deadline)
    return workspace.readers
