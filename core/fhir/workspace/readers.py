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

Each source version has one provider a request: readers_of(workspace) is the workspace's Readers.

    readers = readers_of(workspace, deadline)
    for member in readers.members(workspace.member_entries(expansion)):
        member.provider.display(member.concept)
"""
from collections import namedtuple

from core.concepts.models import Concept
from core.fhir.engine.codesystem import InMemoryCodeSystem
from core.fhir.stored import StoredCodeSystemProvider, with_names
from core.sources.models import Source

# A member as the FHIR layer reads it: its code system, version and code (as core.fhir.workspace.MemberRow gives
# them), the provider of its source version, its concept there (the provider's handle), and its MemberRow
Member = namedtuple('Member', 'system version code provider concept row')


class Readers:
    """The providers of one request's members: `workspace` is open; `deadline`, the request's (time.monotonic()),
    bounds what a stored provider reads."""

    def __init__(self, workspace, deadline=None):
        self.workspace, self.deadline = workspace, deadline
        self.providers = {}  # source version id: its provider

    def provider(self, source_version_id, url=None, row=None):
        """The provider of a source version: of the resource it's loaded from when the request carries it, else of the
        stored version (`row`, when it's been read), named by `url`."""
        if source_version_id not in self.providers:
            resource = self.workspace.carried.get((Source, source_version_id))
            if resource is not None:
                provider = InMemoryCodeSystem(resource)
            else:
                provider = StoredCodeSystemProvider(
                    row or Source.objects.get(id=source_version_id), self.workspace.resolver, url, self.deadline)
            self.providers[source_version_id] = provider
        return self.providers[source_version_id]

    @staticmethod
    def locate(version, code):
        """The row of a code in a version loaded from a carried code system, which holds each code as written: by the
        code itself (locate_carried matches its case)"""
        if not isinstance(code, str) or not code:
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

    def members(self, rows):
        """A Member for each MemberRow whose concept its provider finds, in order. A code in a reserved code space that
        no concept defines (a MemberRow with `reserved`) has none to read."""
        rows = [row for row in rows if row.reserved is None]
        stored = [row for row in rows if not row.carried]
        concepts = {concept.id: concept for concept in with_names(Concept.objects.filter(
            id__in={row.concept_id for row in stored}))} if stored else {}
        versions = {version.id: version for version in Source.objects.filter(
            id__in={row.source_version_id for row in stored} - set(self.providers))} if stored else {}
        found = []
        for row in rows:
            provider = self.provider(row.source_version_id, row.system, versions.get(row.source_version_id))
            concept = provider.locate(row.code) if row.carried else provider.own(concepts.get(row.concept_id))
            if concept is not None:
                found.append(Member(row.system, row.version, row.code, provider, concept, row))
        return found


def readers_of(workspace, deadline=None):
    """The workspace's Readers, made the first time it's asked for (`deadline`, the request's, bounds stored reads)"""
    if getattr(workspace, 'readers', None) is None:
        workspace.readers = Readers(workspace, deadline)
    return workspace.readers
