"""
The source version that selected each concept member of an expansion, as FHIR's rules need it
(ExpansionEvaluation.fhir_rules): two versions of one code system kept apart. Without those rules an expansion's members
are concept versions, a build keeps the newest version of each concept, and an exclusion removes every version of each
concept it selects; nothing here reads or writes ConceptMembership.

Expansion.add_references asks whether a build follows those rules only once it meets something they could change: a
reference or exclusion evaluated in a second version of one source, a reference with value sets, versionsMatch, or an
expansion that already keeps versions apart. Until then, an exclusion removes the same either way. Under them
(Expansion.versions_apart):

- Each concept member records the version of its own source that selected it (ConceptMembership): the version its
  reference was evaluated in, or, for a concept of another source that a cascade reached, that source's HEAD. A concept
  version two releases share is a member of each one it was included from. The expansion's concepts are those that
  have a membership; its mappings are kept as they always were.
- One member per concept per source version: the newest concept version that version selected.
- Exclusions, as the HL7 Terminology Ecosystem IG's overload cases have them. One that names codes or filters in a
  version it states removes them from that version only. Any other (a whole version, or one that states no version)
  removes what it holds from every version of its source: at a member's version when it can be evaluated there (it
  states no version, or a wildcard that names it, and force-system-version doesn't fix its version), else as it holds
  them in its own version. A concept of another source that a cascade reached goes when the exclusion's own selection
  holds it, as before. A reference to a concept version removes that concept version (REF-12). An exclusion with
  value sets and no system removes, in each version, the members every value set it names holds there.
- versionsMatch (an expansion parameter, the value set's own): false keeps every exclusion to its own version; true
  removes in every version, and keeps each concept once, in the newest version that has it (by its source's declared
  version algorithm, else the most recently created; HEAD newest).
- A value set that a reference with a system names (an intersection) holds a candidate concept in a version when its
  own members include that concept in that version; or when one of its includes of that source that can be evaluated
  in that version selects it there and its exclusions leave it; and, when none of its includes of that source can be
  evaluated in that version, when it has that concept at all. It also holds, by code, a candidate whose code it has
  as a member in another copy of that code system version that the public can view: a source version with the same
  canonical URL and version, as FHIR names a code by (system, version, code), codes compared as FHIR spells them. A
  code system a request carries beside a stored one is loaded as such a copy, its concepts new rows. A reference with
  value sets and no system takes the first one's members, each in its version, that the others hold there.
- A value set whose expansion was built without these rules holds each member in the versions it recorded for its
  source that contain that concept version; for a source it recorded none of, as before OCL recorded them, in those its
  references resolve to now. One none of them holds is held by who holds it (unrecorded_placements): its source's HEAD,
  else each live release, else each draft or retired release, else HEAD. A reference with value sets is always
  evaluated: what was saved for it held them by concept version.
- Readers (health, comparison, FHIR's $expand) take a member with no membership left (its source version was
  deleted) as one whose version isn't known.
- An expansion keeps the rules it was built under until something builds it from all its references (a rebuild, a
  release, a new expansion) or it's given its first: Expansion.versions_apart says which. None: without these rules, and
  an edit of it keeps no versions apart, as without them. False: under them, with one version of each source. An edit
  that meets a second one records each member in the one its source had; the expansion keeps them apart from then on.
- An edit of an expansion built under them leaves what it doesn't select. The collection's other exclusions take away
  only what an add brings in. A removal takes away what the references removed selected, in every version, and then adds
  again only those concepts and mappings, as the includes that selected them too do now.
- Without the rules, nothing touches the memberships of an expansion built under them: a build, or an edit that meets
  two versions of a source, clears versions_apart. Its members are then one version a concept, and the next build under
  the rules clears what's left.
"""
from functools import reduce
from operator import or_

from django.db.models import Exists, F, Max, OuterRef, Q
from django.db.models.functions import Lower
from django.db.models.lookups import In
from django.utils.functional import cached_property

from core.common.constants import HEAD
from core.common.utils import decode_string, is_canonical_uri, split_canonical, to_parent_uri
from core.common.versions import is_wildcard, matches, order_key

VERSIONS_MATCH = 'versionsMatch'
MEMBERSHIP_BATCH_SIZE = 5000
MAX_ROOTS_IN_QUERY = 1000


def fhir_spelling(code):
    """A stored code as FHIR's operations spell it, decoded as core.fhir.ops.concepts.fhir_code decodes it"""
    return decode_string(code, plus=False)


def holdable(codes):
    """The codes PostgreSQL can hold: none with a NUL, which a decoded %00 gives"""
    return [code for code in codes if '\x00' not in code]


def ids_of(resources, roots):
    """The ids of the concepts or mappings (a queryset) whose versioned object is one of these. Many are compared here:
    sent with the queries of each reference a build evaluates, they took minutes"""
    if len(roots) <= MAX_ROOTS_IN_QUERY:
        return list(resources.filter(versioned_object_id__in=roots).values_list('id', flat=True))
    return [resource_id for resource_id, root in resources.values_list('id', 'versioned_object_id') if root in roots]


def versions_match(parameters):
    """An expansion's versionsMatch: 'true', 'false', or None when it gives neither"""
    from core.collections.models import ExpansionParameters
    value = (ExpansionParameters.normalize_keys(parameters) if isinstance(parameters, dict) else {}).get(VERSIONS_MATCH)
    value = str(value).strip().lower() if value is not None else None
    return value if value in ('true', 'false') else None


def stated_version(reference):
    """The version a reference names for its source (perhaps a wildcard), or None, read as names_repo_version reads
    it: its version field, a version after '|', or a relative URL's fifth segment"""
    if reference.version:
        return decode_string(reference.version)
    url, version = split_canonical(reference.system or '')
    if version:
        return decode_string(version)
    if url and not is_canonical_uri(url):
        path = to_parent_uri(url.split('?')[0]).strip('/').split('/')
        if len(path) > 4 and path[4] not in ('', HEAD):
            return decode_string(path[4])
    return None


def can_be_at(reference, version, forced=False):
    """Whether a reference can be evaluated in `version` of its source: it states no version (and force-system-version
    doesn't fix it), or states that version, or a wildcard that names it. Never a reference to a concept version"""
    if reference.resource_version or forced:
        return False
    stated = stated_version(reference)
    if not stated:
        return True
    return matches(stated, version.version) if is_wildcard(stated) else stated == version.version


def is_scoped(reference, versions_match_value):
    """Whether an exclusion keeps to its own version: versionsMatch false, or it names codes or filters in a version
    it states and versionsMatch isn't true"""
    if versions_match_value == 'false':
        return True
    return versions_match_value != 'true' and bool(stated_version(reference)) and bool(
        reference.code or reference.filter or reference.cascade)


def source_key(version):
    """What identifies the source a source version is a version of: its owner and code"""
    return version.organization_id, version.user_id, version.mnemonic


def repository_q(version, prefix=''):
    """The source versions of the source `version` is a version of"""
    return Q(**{
        f'{prefix}organization_id': version.organization_id, f'{prefix}user_id': version.user_id,
        f'{prefix}mnemonic': version.mnemonic})


def ids_in(*querysets):
    """The concepts whose id one of these querysets gives (each one column of ids): one IN over their UNION ALL, which
    PostgreSQL answers by the primary key. An OR of IN subqueries it can only answer by reading every concept."""
    from core.concepts.models import Concept
    first, *rest = [queryset.order_by() for queryset in querysets]
    return Concept.objects.filter(id__in=first.union(*rest, all=True) if rest else first)


def concepts_q(querysets, field='versioned_object_id'):
    """Whether a concept is one of those the querysets select, by concept (its versioned object)"""
    return reduce(or_, (Q(**{f'{field}__in': queryset.values('versioned_object_id')}) for queryset in querysets),
                  Q(pk__in=[]))


def newest_first(versions):
    """Versions of one source, newest first: by its declared version algorithm, else the most recently created; HEAD,
    the working copy, first"""
    heads = [version for version in versions if version.version == HEAD]
    releases = [version for version in versions if version.version != HEAD]
    algorithm = releases[0].declared_version_algorithm if releases else None
    if algorithm:
        key = order_key([version.version for version in releases], algorithm)
        releases.sort(key=lambda version: (key(version.version), version.created_at, version.id), reverse=True)
    else:
        releases.sort(key=lambda version: (version.created_at, version.id), reverse=True)
    return heads + releases


def rank_versions(versions):
    """{version id: its place, newest first (0)} among the versions given of its own source (newest_first)"""
    by_source = {}
    for version in versions:
        by_source.setdefault(source_key(version), []).append(version)
    return {version.id: index for of_source in by_source.values()
            for index, version in enumerate(newest_first(of_source))}


def unrecorded_placements(members, recorded_ids):
    """
    For the concept members (a queryset) of an expansion that doesn't keep versions apart that no version it recorded
    holds: (those in their source's HEAD, (concept id, source version id) links for the others). A member is in its
    source's HEAD when HEAD holds it; else in each live release (released, active, not retired) that holds it, as a
    row only a release holds is that release's, not HEAD's; else in each active version that holds it (a draft or a
    retired release); else, when none does (an older row OCL keeps for what took it), in its source's HEAD.
    """
    from core.concepts.models import Concept
    links = Concept.sources.through.objects
    active = links.filter(source__is_active=True).exclude(source__version=HEAD)
    live = Q(source__released=True, source__retired=False)
    unrecorded = members.exclude(sources__id__in=recorded_ids) if recorded_ids else members
    at_head = Exists(links.filter(concept_id=OuterRef('id'), source_id=OuterRef('parent_id'))) | ~Exists(
        active.filter(concept_id=OuterRef('id')))
    elsewhere = unrecorded.exclude(at_head)
    in_live = Exists(active.filter(live, concept_id=OuterRef('id')))
    return unrecorded.filter(at_head), active.filter(
        Q(live, concept_id__in=elsewhere.filter(in_live).values('id')) |
        Q(concept_id__in=elsewhere.exclude(in_live).values('id')))


def legacy_memberships(expansion):
    """(concept id, source version id) for each concept member of an expansion that doesn't keep versions apart: in the
    versions it recorded for the concept's source that contain that concept version, else where
    unrecorded_placements puts it"""
    from core.concepts.models import Concept
    members = expansion.concepts
    recorded = set(expansion.explicit_source_versions.values_list('id', flat=True)) | set(
        expansion.evaluated_source_versions.values_list('id', flat=True))
    pairs = set(Concept.sources.through.objects.filter(
        source_id__in=recorded, concept_id__in=members.values('id')).values_list(
        'concept_id', 'source_id')) if recorded else set()
    at_head, elsewhere = unrecorded_placements(members, recorded)
    return pairs | set(at_head.values_list('id', 'parent_id')) | set(elsewhere.values_list('concept_id', 'source_id'))


class MemberVersions:
    """
    One build's memberships (Expansion.add_references): undecided until the build meets something they could change,
    when it asks the build's evaluation, once, whether it follows FHIR's rules. Then on (memberships recorded and kept
    apart, as the module says) or off (as OCL has always built). While undecided, what each include added is kept in
    memory, so turning on later records it too.
    """

    def __init__(  # pylint: disable=too-many-arguments
            self, expansion, evaluation, references, from_scratch=False, is_edit=False, is_add=False, given_ids=(),
            only=None):
        self.expansion, self.evaluation, self.from_scratch = expansion, evaluation, from_scratch
        self.is_edit, self.is_add = is_edit, is_add  # an edit can also be a removal's re-add, or a refresh of results
        self.given_ids = set(given_ids)  # an add's own references: the others are the collection's other exclusions
        self.kept_to = None  # an edit's, under the rules: the last id of the memberships it found
        # after a removal, {'concepts': versioned object ids, 'mappings': the same}: the only ones its includes bring in
        self.only = only and {rel: set(only[rel]) - {None} for rel in ('concepts', 'mappings')}
        self.version_rules = None  # the build's VersionRules, once it has them
        self.on = None
        # an add under rules other than those it was built under: Expansion.add_references rebuilds it
        self.rebuild = False
        self.reevaluating = True  # whether the build evaluates its references (Expansion.add_references says)
        self.replaying = set()  # the value set versions whose includes are being evaluated again (ImportedValueSet)
        self.versions_match = versions_match(expansion.parameters)
        self.met = None  # source: the ids of the versions references were evaluated in, and those it recorded
        self.captured = []  # (version, ids of the concepts it added) for each include while undecided
        self.heads = {}  # source: its HEAD's id
        self.imports = {}  # value set version id: its ImportedValueSet
        if expansion.versions_apart or evaluation.knows_fhir_rules or self.versions_match or any(
                reference.valueset for reference in references):
            self.decide()
        # whether it's an edit of an expansion built under the rules, which leaves the members it doesn't select
        self.leaves_others = is_edit and expansion.versions_apart is not None and bool(evaluation.fhir_rules)

    @property
    def memberships(self):
        from core.collections.models import ConceptMembership
        return ConceptMembership.objects.filter(expansion_id=self.expansion.id)

    def decide(self):
        if self.on is not None:
            return
        expansion = self.expansion
        self.on = bool(self.evaluation.fhir_rules)
        if self.on and expansion.versions_apart is None and not self.is_whole:
            self.on, self.captured = False, []  # built without the rules: an edit of it follows OCL's own
        elif self.on:
            if self.from_scratch or not expansion.versions_apart:  # none kept from before, or left from before
                self.memberships.delete()
            else:  # none of a concept no longer a member
                members = set(expansion.concepts.values_list('id', flat=True))  # (not a NOT IN: see dedupe)
                self.memberships.filter(id__in=[
                    membership_id for membership_id, concept_id in self.memberships.values_list('id', 'concept_id')
                    if concept_id not in members]).delete()
            if not expansion.versions_apart:
                if self.is_edit:
                    self.record_members()
                else:  # one that started reading saved results has nothing to record: rebuilt
                    self.rebuild = not self.reevaluating
                self.set_versions_apart(True)
            if self.is_edit:
                self.kept_to = self.memberships.aggregate(last=Max('id'))['last'] or 0
            captured, self.captured = self.captured, []
            still = set(expansion.concepts.filter(
                id__in={concept_id for _, ids in captured for concept_id in ids}).values_list('id', flat=True))
            for version, ids in captured:
                self.write(version, ids & still)
        else:
            self.captured = []
            if expansion.versions_apart is not None:  # built under the rules before: no longer, and its memberships are
                self.set_versions_apart(None)  # left unread (a build under the rules clears them)

    def record_members(self):
        """The members an edit finds, each in the one version its source had (legacy_memberships). Those it added before
        it met a second one are recorded where they were evaluated (captured)"""
        from core.collections.models import ConceptMembership
        added = {concept_id for version, ids in self.captured if version for concept_id in ids}
        ConceptMembership.objects.bulk_create([
            ConceptMembership(expansion_id=self.expansion.id, concept_id=concept_id, source_version_id=version_id)
            for concept_id, version_id in legacy_memberships(self.expansion) if concept_id not in added
        ], ignore_conflicts=True, batch_size=MEMBERSHIP_BATCH_SIZE)

    def leaves_found(self, exclusion):
        """Whether a reference is an exclusion that leaves the members an edit found: one it doesn't add"""
        return self.leaves_others and not exclusion.include and exclusion.id not in self.given_ids

    def within_reach(self, exclusion):
        """The memberships an exclusion may take away"""
        if not self.leaves_found(exclusion):
            return self.memberships
        return self.memberships.filter(id__gt=self.kept_to) if self.only is None else self.memberships.filter(
            concept__versioned_object_id__in=self.only['concepts'])

    def brought_in(self, exclusion, concepts):
        """within_reach while undecided, when nothing is recorded: of the concepts (a queryset) it selects"""
        from core.concepts.models import Concept
        return concepts.filter(versioned_object_id__in=Concept.objects.filter(
            id__in=set().union(*(ids for _, ids in self.captured))).values('versioned_object_id')
        ) if self.leaves_found(exclusion) else concepts

    def brought_in_ids(self, exclusion, concept_ids):
        from core.concepts.models import Concept
        return set(self.brought_in(exclusion, Concept.objects.filter(id__in=concept_ids)).values_list(
            'id', flat=True)) if concept_ids and self.leaves_found(exclusion) else concept_ids

    def wanted(self, concepts, mappings):
        """Of what an include selected (querysets), what the build takes (`only`)"""
        return (concepts, mappings) if self.only is None else tuple(
            found.model.objects.filter(id__in=ids_of(found, self.only[rel]))
            for rel, found in (('concepts', concepts), ('mappings', mappings)))

    def wanted_ids(self, concept_ids):
        from core.concepts.models import Concept
        return concept_ids if self.only is None else set(
            ids_of(Concept.objects.filter(id__in=concept_ids), self.only['concepts']))

    @cached_property
    def is_whole(self):
        """Whether what the expansion holds after the build is all this build's: it's built from all its references, or
        for a request, or given its first. The collection's counts, which its row holds, only spare an add to one with
        members the question whether it has other references"""
        version = self.expansion.collection_version
        return not self.is_edit or self.evaluation.is_request_time or self.is_add and not (
            version.active_concepts or version.active_mappings or
            version.references.exclude(id__in=self.given_ids).exists())

    @property
    def is_built_under(self):
        """Whether the expansion is one built under FHIR's rules, when the build follows them"""
        return self.expansion.versions_apart is not None or self.is_whole

    def finish(self):
        """Of a whole build that met nothing the rules could change, records whether it followed them"""
        if self.on is None and not self.evaluation.is_request_time and self.is_whole:
            built_under = False if self.evaluation.fhir_rules else None
            if self.expansion.versions_apart is not built_under:
                self.set_versions_apart(built_under)

    def set_versions_apart(self, value):
        from core.collections.models import Expansion
        self.expansion.versions_apart = value
        Expansion.objects.filter(id=self.expansion.id).update(versions_apart=value)

    def meet(self, versions):
        """The versions a reference is evaluated in: a second version of one source decides, counting those a build
        that adds to the expansion finds it recorded before"""
        if self.on is not None or not versions:
            return
        if self.met is None:
            self.met = {}
            if not self.from_scratch:
                for relation in ('explicit_source_versions', 'evaluated_source_versions'):
                    for version in getattr(self.expansion, relation).all():
                        self.met.setdefault(source_key(version), set()).add(version.id)
        for version in versions:
            met = self.met.setdefault(source_key(version), set())
            met.add(version.id)
            if len(met) > 1:
                self.decide()
                return

    def head_id(self, version):
        """The id of the HEAD of the source `version` is a version of"""
        from core.sources.models import Source
        if version.version == HEAD:
            return version.id
        key = source_key(version)
        if key not in self.heads:
            self.heads[key] = Source.objects.filter(repository_q(version), version=HEAD).values_list(
                'id', flat=True).first()
        return self.heads[key]

    def canonical_url(self, version):
        """The canonical URL of the code system `version` is a version of: its own, else its HEAD's"""
        from core.sources.models import Source
        return version.canonical_url or Source.objects.filter(id=self.head_id(version)).values_list(
            'canonical_url', flat=True).first()

    def forced(self, reference):
        rules = self.version_rules
        return bool(rules and rules.force and rules.applies_to(reference) and rules.force.find(
            *rules.keys_of(reference)))

    # --- recording ---
    def capture(self, versions, concepts_updated):
        """What an include evaluated in `versions` added while undecided (concepts_updated: the queryset it added, or
        False), for decide(). One that no longer resolves has no version, and adds what was saved for it"""
        if self.on is None and concepts_updated is not False:
            self.captured.append((versions[0] if versions else None, {concept.pk for concept in concepts_updated}))

    def record(self, version, concept_ids):
        """Concepts `version` selected that the build included: written when on, captured while undecided"""
        if self.on:
            self.write(version, concept_ids)
        elif self.on is None and concept_ids:
            self.captured.append((version, set(concept_ids)))

    def record_found(self, results, included, batch):
        """What code references a CodeReferenceBatch evaluated found in each version, of the concepts `included`,
        recorded once a version"""
        by_version = {}
        for reference, versions, _ in results:
            for version, concept_id in batch.found_by_version(reference, versions):
                if concept_id in included:
                    by_version.setdefault(version, set()).add(concept_id)
        for version, concept_ids in by_version.items():
            self.record(version, concept_ids)

    def write(self, version, concept_ids):
        """Memberships in `version` of these concepts (none when it's None, as capture can say); a concept of another
        source at that source's HEAD"""
        from core.concepts.models import Concept
        if not concept_ids or not version:
            return
        from core.collections.models import ConceptMembership
        head_id = self.head_id(version)
        ConceptMembership.objects.bulk_create([
            ConceptMembership(expansion_id=self.expansion.id, concept_id=concept_id,
                              source_version_id=version.id if parent_id == head_id else parent_id)
            for concept_id, parent_id in Concept.objects.filter(id__in=concept_ids).values_list('id', 'parent_id')
        ], ignore_conflicts=True, batch_size=MEMBERSHIP_BATCH_SIZE)

    # --- includes and exclusions ---
    def include(self, selection, apply_parameters):
        """Each (version, concepts) a reference selected, with the expansion's parameters applied, added and recorded
        in that version: the concepts it added (a queryset), or False when it selected nothing"""
        from core.concepts.models import Concept
        included, found = set(), False
        for version, concepts in selection:
            if not concepts.exists():
                continue
            found = True
            ids = set(apply_parameters(concepts, True).values_list('id', flat=True))
            if ids:
                self.expansion.concepts.add(*ids)
                self.write(version, ids)
                included |= ids
        return Concept.objects.filter(id__in=included) if found else False

    def exclude(self, reference, selection):
        """
        Takes away what an exclusion removes (the module says what): (version, concepts) for each version it was
        evaluated in. The concepts no longer members (a queryset), or False when it selected nothing
        """
        from core.concepts.models import Concept
        if reference.resource_version:
            # what it selected decides: those concept versions, in every version (but its own, versionsMatch false)
            selection = [(version, concepts) for version, concepts in selection if concepts.exists()]
            if not selection:
                return False
            doomed = reduce(or_, (
                Q(concept_id__in=concepts.values('id'), **(
                    {'source_version_id': version.id} if self.versions_match == 'false' else {}))
                for version, concepts in selection))
        elif not reference.system:  # in each version, what every value set it names holds there, as it selects
            if not self.imported(reference) or reference.unapplied_valuesets:
                return False
            doomed = self.removed_by_value_sets(reference)
        elif not selection:  # one with a system can hold concepts at another version than its own
            return False
        else:
            doomed = self.removed_by(reference, selection)
        memberships = self.memberships
        doomed = self.within_reach(reference).filter(doomed)
        concept_ids = set(doomed.values_list('concept_id', flat=True))
        doomed.delete()
        gone = concept_ids - set(memberships.filter(concept_id__in=concept_ids).values_list('concept_id', flat=True))
        if gone:
            self.expansion.concepts.remove(*gone)
        return Concept.objects.filter(id__in=gone)

    def removed_by(self, reference, selection):
        """The memberships an exclusion with a system removes (a Q): in each version of its source they're in; and
        those of concepts of other sources (a cascade reaches them) that its own selection holds"""
        from core.sources.models import Source
        own = {version.id: concepts for version, concepts in selection}
        scoped, forced = is_scoped(reference, self.versions_match), self.forced(reference)
        source = selection[0][0]
        doomed = ~repository_q(source, 'source_version__') & concepts_q(
            list(own.values()), 'concept__versioned_object_id')
        for version in Source.objects.filter(
                repository_q(source), id__in=self.within_reach(reference).values('source_version_id')):
            if version.id in own:
                held = [own[version.id]]
            elif scoped:
                continue
            elif can_be_at(reference, version, forced):
                held = [reference.get_concepts(version)[0]]
            else:
                held = list(own.values())
            doomed |= Q(source_version_id=version.id) & concepts_q(held, 'concept__versioned_object_id')
        return doomed

    def removed_by_value_sets(self, reference):
        """The memberships an exclusion with value sets and no system removes (a Q): in each version they're in, those
        every value set it names holds there"""
        from core.concepts.models import Concept
        from core.sources.models import Source
        memberships, doomed = self.within_reach(reference), Q(pk__in=[])
        for version in Source.objects.filter(id__in=memberships.values('source_version_id')):
            held = self.held_by_value_sets(reference, version, Concept.objects.filter(
                id__in=memberships.filter(source_version_id=version.id).values('concept_id')))
            doomed |= Q(source_version_id=version.id) & concepts_q([held], 'concept__versioned_object_id')
        return doomed

    def held_by_value_sets(self, reference, version, candidates):
        """Of the candidates (concepts in `version`), those every value set a reference with no system names holds
        there, as it selects them (its code, its filter)"""
        for value_set in self.imported(reference):
            candidates = value_set.held_at(version, candidates)
        if reference.code:
            candidates = candidates.filter(mnemonic=decode_string(reference.code))
        if reference.should_apply_filter():
            candidates = reference._apply_filters(candidates, candidates.model)  # pylint: disable=protected-access
        return candidates

    def exclude_found(self, results, batch):
        """Code references a CodeReferenceBatch evaluated, each taken away as an exclusion: the ids of the concepts no
        longer members"""
        from core.concepts.models import Concept
        excluded = set()
        for reference, versions, _ in results:
            found = dict(batch.found_by_version(reference, versions))
            removed = self.exclude(reference, [
                (version, Concept.objects.filter(id=found[version]) if version in found else Concept.objects.none())
                for version in versions])
            if removed is not False:
                excluded |= set(removed.values_list('id', flat=True))
        return excluded

    def dedupe(self):
        """One membership per concept per version, the newest concept version; with versionsMatch true, each concept
        once, in its newest version. The expansion's concepts are then those that have one"""
        from core.sources.models import Source
        # worked out here from one read. A NOT IN or a join over them can take PostgreSQL minutes: past its work_mem
        # (130,000 memberships at its default), or while it has no statistics of a new expansion's
        rows = list(self.memberships.values_list(
            'id', 'concept_id', 'source_version_id', 'concept__versioned_object_id'))
        kept = {}
        for row in rows:
            if row[2:] not in kept or row[1] > kept[row[2:]][1]:
                kept[row[2:]] = row
        if self.versions_match == 'true':
            rank = rank_versions(Source.objects.filter(id__in={version_id for version_id, _ in kept}))
            newest = {}
            for (version_id, concept), row in kept.items():
                if concept not in newest or rank[version_id] < rank[newest[concept][2]]:
                    newest[concept] = row
            kept = newest
        kept_ids = {row[0] for row in kept.values()}
        # a member with no membership (its version was deleted) stays, its version not known
        unknown = set() if self.from_scratch else set(self.expansion.concepts.values_list('id', flat=True)) - {
            row[1] for row in rows}
        self.memberships.filter(id__in=[row[0] for row in rows if row[0] not in kept_ids]).delete()
        self.expansion.concepts.set(unknown.union(self.memberships.values_list('concept_id', flat=True)))

    # --- value sets ---
    def imported(self, reference):
        """The value sets a reference names, as an intersection reads them, those it can apply"""
        found = []
        imports = reference.value_set_imports  # under the expansion's version parameters (core.collections.imports)
        for version in reference.resolve_valueset_versions:
            expansion = reference.valueset_expansions.get(version.id)
            if expansion:
                # by what it read, and how: one version can be read as built, or evaluated again under other parameters
                key = (version.id, id(expansion), id(imports))
                if key not in self.imports:
                    self.imports[key] = ImportedValueSet(self, version, expansion, imports)
                found.append(self.imports[key])
        return found

    def import_versions(self, reference):
        """The source versions a reference with value sets and no system is evaluated in: those the first value set
        has members in, but one its evaluation answers as not found (ExpansionEvaluation.hides: at request time, one the
        caller can't view), as a reference to a code system finds nothing there"""
        imported = self.imported(reference)
        if not imported or reference.unapplied_valuesets:
            return []
        return [version for version in imported[0].versions if not reference.evaluation.hides(version)]

    def candidates(self, reference, system_version, member_version):
        """
        The concepts a reference with value sets starts from (CollectionReference.get_resource_queryset_from_system_and_
        valueset): with a system, those of `system_version` that every value set holds there; with none, the first
        value set's members in `member_version` that the others hold there. None when a value set can't be applied
        """
        if reference.unapplied_valuesets:
            return None
        imported = self.imported(reference)
        if system_version is not None:
            version, queryset = system_version, reference.get_system_queryset('concepts', system_version)
            if queryset is None:
                return None
        else:
            if not imported:
                return None
            version, queryset = member_version, imported[0].members_at(member_version)
            imported = imported[1:]
        for value_set in imported:
            queryset = value_set.held_at(version, queryset)
        return queryset


class ImportedValueSet:
    """A value set version a reference names, with its default expansion, as an intersection under FHIR's rules reads
    it (the module says how)"""

    def __init__(self, member_versions, collection_version, expansion, imports=None):
        self.member_versions, self.collection_version, self.expansion = member_versions, collection_version, expansion
        # how its own references read their imports, as its evaluation under the expansion's version parameters would
        self.imports = imports.inner(collection_version) if imports else None
        self.versions_match = versions_match(expansion.parameters)
        self.keeps_versions_apart = bool(expansion.versions_apart)
        self.by_code = {}  # version id: held_by_code's Q

    @cached_property
    def recorded_ids(self):
        """The source versions its expansion recorded and, for its members of sources it recorded none of (OCL built it
        before it recorded them), those its references resolve to, but one the creator of the collection importing it
        (at request time, the caller) can't view"""
        from core.collections.models import CollectionReference
        from core.sources.models import Source
        recorded = set(self.expansion.explicit_source_versions.values_list('id', flat=True)) | set(
            self.expansion.evaluated_source_versions.values_list('id', flat=True))
        head_id, can_view = self.member_versions.head_id, self.member_versions.evaluation.can_view
        head_ids = {head_id(version) for version in Source.objects.filter(id__in=recorded)}
        if self.expansion.concepts.exclude(parent_id__in=head_ids).exists():
            importer = CollectionReference(
                created_by_id=self.member_versions.expansion.collection_version.created_by_id)
            recorded |= {version.id for version in self.resolve_references() if
                         head_id(version) not in head_ids and can_view(version, importer)}
        return recorded

    def resolve_references(self):  # pylint: disable=too-many-locals
        """
        The source versions a build without the rules would record for its references now, resolved as it would: the one
        each states; for one that states none, the one its system-version gives, else the latest release, else HEAD; and
        for a concept version, the one those used, else the same. Each way of naming a source is resolved once, however
        many references use it.
        """
        from core.collections.evaluation import ExpansionEvaluation
        from core.collections.models import CollectionReference, Expansion, ExpansionParameters
        evaluation = ExpansionEvaluation(fhir_rules=False)
        namespace = Expansion.get_system_version_namespace(self.collection_version.parent_url)
        given = {
            source_key(version): version for _, version in Expansion.resolve_system_version_entries(
                ExpansionParameters.get_system_version(self.expansion.parameters), namespace, evaluation) if version.id}
        references = self.collection_version.references.filter(system__isnull=False)
        no_concept_version = Q(resource_version__isnull=True) | Q(resource_version='')
        used, found = {}, []
        for names_concept_version, named in (
                (False, references.filter(no_concept_version)), (True, references.exclude(no_concept_version))):
            for fields in named.values('system', 'version', 'namespace').order_by().distinct():
                reference = CollectionReference(**fields)
                reference.set_evaluation(evaluation)
                reference.__dict__['resolution_namespace'] = reference.namespace or namespace
                resolved = reference.resolve_expression_system_version
                if resolved and not reference.names_repo_version:
                    key = source_key(resolved)
                    resolved = used.get(key, resolved) if names_concept_version else given.get(key, resolved)
                    used[key] = resolved
                if resolved:
                    found.append(resolved)
        return found

    def membership_ids(self, field, **filters):
        """`field` ('concept_id' or 'source_version_id') of the memberships its expansion records that match
        `filters`: a subquery, or, for an import evaluated in a rolled-back transaction
        (core.collections.imports.EvaluatedImport), what it read before the rollback"""
        from core.collections.imports import EvaluatedImport
        from core.collections.models import ConceptMembership
        if isinstance(self.expansion, EvaluatedImport):
            return {row[field] for row in self.expansion.memberships if all(
                row[key] == value for key, value in filters.items())}
        return ConceptMembership.objects.filter(expansion_id=self.expansion.id, **filters).values(field)

    @cached_property
    def versions(self):
        """The source versions it has members in"""
        from core.sources.models import Source
        if self.keeps_versions_apart:
            return list(Source.objects.filter(id__in=self.membership_ids('source_version_id')).order_by('id'))
        members = self.expansion.concepts
        at_head, elsewhere = unrecorded_placements(members, self.recorded_ids)
        return list(Source.objects.filter(
            Q(id__in=self.recorded_ids, concepts__in=members.values('id')) | Q(id__in=at_head.values('parent_id')) |
            Q(id__in=elsewhere.values('source_id'))).distinct().order_by('id'))

    def members_at(self, version):
        """Its concept members in `version` (legacy_memberships' versions for an expansion built without the rules)"""
        from core.concepts.models import Concept
        if self.keeps_versions_apart:
            return Concept.objects.filter(id__in=self.membership_ids('concept_id', source_version_id=version.id))
        members = self.expansion.concepts
        found = [members.filter(sources__id=version.id).values('id')] if version.id in self.recorded_ids else []
        at_head, elsewhere = unrecorded_placements(members, self.recorded_ids)
        if version.version == HEAD:
            found.append(at_head.filter(parent_id=version.id).values('id'))
        else:
            found.append(elsewhere.filter(source_id=version.id).values('concept_id'))
        return ids_in(*found)  # (recorded there, or placed there unrecorded: never an OR of the two)

    @cached_property
    def references(self):
        """
        (include references, exclusions) to a code system, each with the source its system resolves to (the id of its
        HEAD), or that its own force-system-version sends it to; and its exclusions of value sets alone. Read as its
        expansion evaluated them: under the build's evaluation, its value set locks and its default-valueset-version;
        each system written alike resolved once
        """
        from core.collections.models import CollectionReference, Expansion
        resolved, includes, exclusions, value_set_exclusions = {}, [], [], []
        # the namespace its own references resolve in, read once, as Expansion.add_references reads it
        namespace = Expansion.get_system_version_namespace(self.collection_version.parent_url)
        expansion = self.expansion
        locks = list(expansion.evaluated_collection_versions.filter(is_active=True).order_by('-id')) if (
            expansion.built_with or CollectionReference.is_expansion_locked_repo_version_on()) else None
        value_set_versions = self.rules.value_set_versions if self.rules else None
        for reference in self.collection_version.references.all():
            if reference.is_mapping:
                continue
            reference.set_evaluation(self.member_versions.evaluation)
            if not reference.namespace:
                reference.__dict__['resolution_namespace'] = namespace
            if locks is not None or value_set_versions or self.imports:
                reference.set_valueset_locks(locks, value_set_versions, self.imports)
            if not reference.system:
                if not reference.include and reference.valueset:
                    value_set_exclusions.append(reference)
                continue
            key = (
                reference.system, reference.version, reference.resolution_namespace, bool(reference.resource_version))
            if key not in resolved:
                resolved[key] = self.sources_of(reference)
            for head_id in resolved[key][:1] if reference.include else resolved[key]:
                (includes if reference.include else exclusions).append((reference, head_id))
        return includes, exclusions, value_set_exclusions

    def sources_of(self, reference):
        """
        The HEADs of the sources one of its references is read as of, the first for an include: the one its own
        force-system-version sends it to, then the one its system resolves to. An exclusion is read as of both, since
        from its own it takes away what it selects in the forced version, as its expansion's build did.
        """
        rule = self.forced(reference)
        versions = (rule.version if rule is not None else None, reference.resolve_expression_system_version)
        return list(dict.fromkeys(self.member_versions.head_id(version) for version in versions if version))

    @cached_property
    def rules(self):
        """Its expansion's own version parameters under FHIR's rules (core.collections.version_rules), or None"""
        from core.collections.version_rules import VersionRules
        return VersionRules.of(self.expansion, self.member_versions.evaluation)

    def forced(self, reference):
        """The VersionRule its own force-system-version fixes a reference's version by, or None"""
        rules = self.rules
        if not rules or not rules.force or not rules.applies_to(reference):
            return None
        return rules.force.find(*rules.keys_of(reference))

    def can_be(self, reference, version):
        """Whether one of its references can be evaluated in `version`: as can_be_at, or, when its own
        force-system-version fixes the reference's version, only in that version"""
        rule = self.forced(reference)
        if rule is not None:
            return bool(rule.version) and rule.version.id == version.id
        return can_be_at(reference, version)

    def held_at(self, version, candidates):
        """The candidates (concepts in `version`) it holds there, and those it holds by code (held_by_code). One that
        leads back to a value set being evaluated again holds there only its own members in that version. Its own rule
        on retired concepts (Collection.include_retired) leaves retired candidates out, as its build does"""
        from core.collections.models import ExpansionParameters
        if ExpansionParameters.leaves_retired_out(self.collection_version):
            candidates = ExpansionParameters({}, True, retired_left_out=True).apply(candidates)
        replaying = self.member_versions.replaying
        if self.collection_version.id in replaying:
            held = concepts_q([self.members_at(version)])
        else:
            replaying.add(self.collection_version.id)
            try:
                held = self.held_at_version(version)
            finally:
                replaying.discard(self.collection_version.id)
        return candidates.filter(held | self.held_by_code(version))

    def held_by_code(self, version):
        """
        A Q for the concepts of `version` whose code it has as a member in another copy of that code system version:
        a source version with the same canonical URL and version (never HEAD, which names no version), active, with an
        active HEAD, and both public, since who may view a private one depends on a caller the evaluation doesn't know.
        FHIR names a code by (system, version, code), and the copy's concepts are other rows. Codes compare as FHIR's
        operations spell them (fhir_spelling: OCL may store one percent-encoded); a member row deleted since doesn't
        count. Worked out once a version a build, however many references ask.
        """
        if version.id not in self.by_code:
            self.by_code[version.id] = self.code_matches(version)
        return self.by_code[version.id]

    def code_matches(self, version):
        from core.sources.models import Source
        canonical_url = self.member_versions.canonical_url
        if version.version == HEAD or not canonical_url(version):
            return Q(pk__in=[])
        public_head = Source.objects.filter(
            Q(organization_id=OuterRef('organization_id')) | Q(user_id=OuterRef('user_id')),
            mnemonic=OuterRef('mnemonic'), version=HEAD, is_active=True, retired=False,
            public_access__in=Source.PUBLIC_ACCESS_VALUES)
        copies = Source.objects.filter(Source.get_viewable_versions_criteria(None), Exists(public_head), id__in=[
            other.id for other in self.versions if other.id != version.id and other.version == version.version and
            canonical_url(other) == canonical_url(version)])
        if not copies:
            return Q(pk__in=[])
        members = ids_in(*(self.members_at(copy).values('id') for copy in copies)).filter(is_active=True)
        as_written = members.exclude(mnemonic__contains='%')  # spelled as FHIR spells them
        spelled = {fhir_spelling(code) for code in members.filter(mnemonic__contains='%').values_list(
            'mnemonic', flat=True)}
        encoded = {}  # the version's codes OCL stores percent-encoded, as FHIR spells them: its rows and their HEADs
        for concept_id, head_row_id, code in version.concepts.filter(mnemonic__contains='%').values_list(
                'id', 'versioned_object_id', 'mnemonic'):
            encoded[concept_id] = encoded[head_row_id] = fhir_spelling(code)
        found = spelled | set(as_written.filter(mnemonic__in=holdable(encoded.values())).values_list(
            'mnemonic', flat=True))
        return (~Q(mnemonic__contains='%') & (Q(mnemonic__in=as_written.values('mnemonic')) | Q(
            mnemonic__in=holdable(spelled)))) | Q(id__in=[concept_id for concept_id, code in encoded.items()
                                                       if code in found])

    def held_at_version(self, version):
        """A Q for the concepts of `version` it holds there, by its members and includes"""
        head_id = self.member_versions.head_id(version)
        includes = [reference for reference, source in self.references[0] if source == head_id]
        able = [reference for reference in includes if self.can_be(reference, version)]
        if not able:  # none can be at that version: all of them count
            return Q(versioned_object_id__in=self.expansion.concepts.values('versioned_object_id'))
        held = [self.members_at(version)]
        codes = {}  # viewer id: (a reference they view for, the codes of those plain code references), one query each
        for reference in able:
            if stated_version(reference) == version.version or self.forced(reference):
                continue  # its members in that version are its own
            if reference.is_plain_code_reference:
                codes.setdefault(reference.evaluation.viewer_id(reference), (reference, set()))[1].add(
                    decode_string(reference.code))
            else:
                held.append(self.leaving(self.evaluated(reference, version), version, head_id))
        for reference, viewer_codes in codes.values():
            if reference.evaluation.can_view(version, reference):
                concepts = version.concepts.filter(self.with_codes(version, viewer_codes))
                if version.is_head:
                    concepts = concepts.filter(id=F('versioned_object_id'))
                held.append(self.leaving(concepts, version, head_id))
        return concepts_q(held)

    @staticmethod
    def with_codes(version, codes):
        """A Q for the concepts of `version` with these codes (decoded), as a reference to one code finds it there
        (CodeReferenceBatch): exactly, or in a source that ignores case, for a code with no exact match, the newest
        concept whose code differs from it only in case"""
        from core.collections.filters import codes_ignore_case
        exact = Q(mnemonic__in=codes)
        if not codes_ignore_case(version):
            return exact
        matched = set(version.concepts.filter(exact).values_list('mnemonic', flat=True))
        folded = {code.lower() for code in codes if code not in matched}
        if not folded:
            return exact
        concepts = version.concepts.filter(In(Lower('mnemonic'), folded))
        if version.is_head:
            concepts = concepts.filter(id=F('versioned_object_id'))
        newest = {}
        for code, concept_id in concepts.values_list('mnemonic', 'id'):
            newest[code.lower()] = max(concept_id, newest.get(code.lower(), concept_id))
        return exact | Q(id__in=newest.values())

    def evaluated(self, reference, version):
        """What one of its references selects in `version`, its own value sets read as this module reads them"""
        reference._member_versions = self.member_versions  # pylint: disable=protected-access
        try:
            return reference.get_concepts(version)[0]
        finally:
            reference._member_versions = None  # pylint: disable=protected-access

    def leaving(self, concepts, version, head_id):
        """The concepts its expansion's parameters and its exclusions of that source leave in `version`"""
        concepts = self.expansion.apply_parameters(concepts, True)
        for exclusion in [reference for reference, source in self.references[1] if source == head_id]:
            rule = self.forced(exclusion)
            own = rule.version if rule is not None else exclusion.own_system_version
            if not own:
                continue
            if own.id == version.id or (
                    not is_scoped(exclusion, self.versions_match) and self.can_be(exclusion, version)):
                removed = self.evaluated(exclusion, version)
            elif is_scoped(exclusion, self.versions_match):
                continue
            else:
                removed = self.evaluated(exclusion, own)
            concepts = concepts.exclude(versioned_object_id__in=removed.values('versioned_object_id'))
        for exclusion in self.references[2]:  # of value sets alone: what all of them hold in `version`, as it selects
            if self.member_versions.imported(exclusion) and not exclusion.unapplied_valuesets:
                removed = self.member_versions.held_by_value_sets(exclusion, version, concepts)
                concepts = concepts.exclude(versioned_object_id__in=removed.values('versioned_object_id'))
        return concepts
