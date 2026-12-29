"""
The reserved codes an expansion holds under FHIR's rules (ExpansionEvaluation.fhir_rules): codes in a source version's
reserved code spaces (core.sources.reserved_codes) that no concept of the version defines. They have no concept, so
they're recorded apart from the expansion's concept members, in Expansion.reserved_codes, one entry each:

- {url, version, id, code}: a reserved code that's a member, listed (the source version's canonical URL, label and id);
- {url, version, id, all: true, except: [code, ...]}: every code in the version's reserved code spaces is a member,
  which the expansion can't list (Expansion.has_unlisted_members), but those an exclusion took away (`except`, when
  any).

What holds them, as a build evaluates its references in the versions each resolves to that its viewer may see:

- a reference to one code (CollectionReference.is_plain_code_reference) that a version holds no concept of, the code in
  one of that version's reserved code spaces: the code;
- a reference to all of a code system (whole_code_system): all of the version's reserved code spaces; narrowed to some
  codes (ExpansionEvaluation.narrowed_to), those of them in its reserved code spaces that it holds no concept of;
- nothing else: a filter, a cascade or a value set selects concepts, so never a reserved code.

A version holds a concept of a code when it holds one with the code, or with a form OCL stores the code in (a stored
ND53.Y%26XK70 is FHIR's ND53.Y&XK70: core.collections.filters.fhir_spelling), whose references are evaluated together;
a code that is itself percent-encoded (X%26 as a carried code system writes it) is only its own.

Exclusions and versions follow the rules concept members follow (MemberVersions): an exclusion that
names a code in a version it states keeps to that version, as every exclusion does with versionsMatch false; any other
takes away what it holds from every version of its source: at a member's version when it can be evaluated there (it
states no version, or a wildcard that names it), else as it holds them in its own version (a code it defines, or one in
its reserved code spaces; an entry for all of another version's reserved code spaces when its own are the same). With
versionsMatch true, each code of a source is kept once, in the newest version that holds it, a reserved code ranked
with the concept members of the same code.

Nothing is read or recorded under OCL's own rules, nor for a version with no reserved code space.
"""
from django.db.models import F
from django.db.models.functions import Lower
from django.db.models.lookups import In

from core.collections.filters import codes_ignore_case, fhir_spelling
from core.sources.supplements import spellings
from core.common.utils import holdable
from core.common.utils import decode_string
from core.sources.reserved_codes import code_spaces, space_of


def whole_code_system(reference):
    """Whether a reference selects all of a code system: a system, and no code, filter, value set or cascade"""
    return bool(reference.system) and not (
        reference.code or reference.filter or reference.valueset or reference.cascade or reference.resource_version or
        reference.is_mapping)


def same_code(version, one, other):
    """Whether two codes are one, as a source version compares codes"""
    return one == other or (codes_ignore_case(version) and one.lower() == other.lower())


def excepted(entry, version, code):
    """Whether an entry for all of a version's reserved code spaces leaves a code out: an exclusion took it away"""
    return any(same_code(version, left_out, code) for left_out in entry.get('except') or [])


def held_by(version, stored):
    """Whether concepts with these codes (as stored) define a code, as a source version compares codes: one has the
    code, or, percent-encoded as OCL stores reserved characters, has it as FHIR spells it. A test of a code, its set
    worked out once"""
    fold = str.lower if codes_ignore_case(version) else str
    defined = {fold(item) for code in stored for item in (code, fhir_spelling(code))}
    return lambda code: fold(code) in defined


def unheld_codes(version, codes):
    """Of these codes (each form of a code OCL may store it in, say), those a source version holds no concept of, as it
    compares codes (held_by), sorted"""
    if not codes:
        return []
    concepts = version.concepts.filter(is_active=True)
    if version.is_head:
        concepts = concepts.filter(id=F('versioned_object_id'))
    held = concepts.filter(In(Lower('mnemonic'), {code.lower() for code in codes})) if codes_ignore_case(
        version) else concepts.filter(mnemonic__in=codes)
    is_held = held_by(version, set(held.values_list('mnemonic', flat=True)))
    return sorted(code for code in set(codes) if not is_held(code))


def can_hold(reference):
    """Whether a reference can hold reserved codes, or take them away"""
    return reference.is_plain_code_reference or whole_code_system(reference)


def may_hold(expansion, references):
    """Whether any of these includes can hold reserved codes of a source version the expansion recorded; with
    versionsMatch true, or keep them out: a newer version's concept outranks an older one's reserved code"""
    from core.collections.models import ExpansionParameters
    is_ranked = ExpansionParameters.versions_match(expansion.parameters) == 'true'
    references = [reference for reference in references if is_ranked or can_hold(reference)]
    versions = [version for relation in ('explicit_source_versions', 'evaluated_source_versions')
                for version in getattr(expansion, relation).all() if code_spaces(version)] if references else []
    return any(is_ranked or not reference.code or space_of(version, decode_string(reference.code))
               for version in versions for reference in references)


class ReservedMembers:
    """One build's reserved codes (Expansion.reserved_codes): `from_scratch`, it starts from none, else from what the
    expansion holds. `kept`: the build's MemberVersions"""

    def __init__(self, expansion, evaluation, kept, from_scratch=False):
        from core.collections.models import ExpansionParameters
        self.expansion, self.evaluation, self.kept = expansion, evaluation, kept
        self.entries = [] if from_scratch else list(expansion.reserved_codes or [])
        self.versions_match = ExpansionParameters.versions_match(expansion.parameters)
        self.versions = {}  # source version id: the version, for its entries
        self.unheld = {}  # (source version id, code): whether the version holds no concept of the code (reaches)

    def versions_of(self, entries):
        """{id: source version} of the entries' versions, read once"""
        from core.sources.models import Source
        missing = {entry.get('id') for entry in entries} - set(self.versions)
        if missing:
            self.versions.update((version.id, version) for version in Source.objects.filter(id__in=missing))
        return self.versions

    def reserves(self, version):
        """Whether a version's reserved code spaces count here: it has some that RE2 can run (read first, so a build
        that meets none never asks the rules), under FHIR's rules, in an expansion built under them: one that wasn't has
        none until it's rebuilt"""
        return bool(code_spaces(version)) and self.evaluation.fhir_rules and self.kept.is_built_under

    @staticmethod
    def entry(version, code=None):
        found = {'url': version.canonical_url, 'version': version.version, 'id': version.id}
        return {**found, 'code': code} if code is not None else {**found, 'all': True}

    def add(self, entry):
        # (one for all of a version's can leave some out: except)
        if entry not in ({key: value for key, value in held.items() if key != 'except'} for held in self.entries):
            self.entries.append(entry)

    def reaches(self, reference, own, version, code=None):
        """Whether an exclusion evaluated in its own version (`own`) takes away a code (else all) held in `version`:
        its own version; else, when it isn't scoped to it (is_scoped), another version of its source at which it can be
        evaluated (can_be_at), or that holds what it holds in its own version: the code, or the same reserved code
        spaces"""
        if version.id == own.id:
            return True
        if reference.is_scoped(self.versions_match) or version.repository_key != own.repository_key:
            return False
        if reference.can_be_evaluated_at(version):
            return True
        if code is not None:  # its own version holds the code: in a reserved code space, or as a concept
            if space_of(own, code):
                return True
            if (own.id, code) not in self.unheld:  # the same for each entry an exclusion is checked against
                self.unheld[(own.id, code)] = bool(unheld_codes(own, [code]))
            return not self.unheld[(own.id, code)]
        return {space['pattern'] for space in code_spaces(version)} == {space['pattern'] for space in code_spaces(own)}

    def remove(self, reference, own, code=None):
        """What an exclusion evaluated in its own version (`own`) takes away (reaches): every entry of a version; or
        (`code`) its entry of that code, as the version compares codes, and from its entry for all of its reserved code
        spaces, that code too (`except`)"""
        versions = self.versions_of(self.entries)
        kept = []
        for entry in self.entries:
            version = versions.get(entry.get('id'))
            held = entry.get('code')
            if version is None or not self.reaches(reference, own, version, code if code is not None else held):
                kept.append(entry)
            elif code is not None and entry.get('all'):
                if not excepted(entry, version, code):
                    entry = {**entry, 'except': sorted({*(entry.get('except') or []), code})}
                kept.append(entry)
            elif code is not None and not same_code(version, held or '', code):
                kept.append(entry)
        self.entries = kept

    # --- as references are evaluated ---
    def take_codes(self, results, batch, include):
        """References to one code a CodeReferenceBatch evaluated (its results: (reference, versions, concept ids)):
        included, each code in a reserved code space of a version that holds no concept of it, under any form of it
        those references name, is a member there, and isn't a reference that found nothing; excluded, it's taken away
        from each version it's evaluated in"""
        found = {}  # version id: the codes (as stored) references found a concept of there
        held = {}  # version id: whether those define a code (held_by)
        for reference, versions, _ in results:
            for version, _ in batch.found_by_version(reference, versions):
                found.setdefault(version.id, set()).add(decode_string(reference.code))
        for reference, versions, _ in results:
            code = decode_string(reference.code)
            if batch.narrowed_out(code):
                continue
            for version in versions:
                if not include:  # wherever the code is held, whether or not this version reserves code spaces
                    if self.entries and batch.can_view(version, reference):
                        self.remove(reference, version, code)
                    continue
                if not self.reserves(version) or not batch.can_view(version, reference):
                    continue
                if version.id not in held:
                    held[version.id] = held_by(version, found.get(version.id, set()))
                if not held[version.id](code) and space_of(version, code):
                    self.add(self.entry(version, code))
                    reference.unresolved_reason = None

    def take_whole(self, reference, versions, include):
        """A reference to all of a code system (whole_code_system), evaluated in `versions`: included, all of each
        version's reserved code spaces, or narrowed, its codes in them the version holds no concept of; excluded, every
        entry of each version goes"""
        if not whole_code_system(reference):
            return
        for version in versions:
            if not include:
                if self.entries and reference.evaluation.can_view(version, reference):
                    self.remove(reference, version)
                continue
            if not self.reserves(version) or not reference.evaluation.can_view(version, reference):
                continue
            if self.evaluation.codes is None:
                self.add(self.entry(version))
            else:  # those of its codes in a reserved code space that it holds under none of their forms
                for code in unheld_codes(version, self.evaluation.codes):
                    if space_of(version, code):
                        self.add(self.entry(version, code))

    def take_saved(self, reference, versions, include):
        """A reference added to a default expansion that reads what was saved for it, which is concepts alone: what it
        holds here, as take_codes and take_whole have it"""
        if not (any(map(self.reserves, versions)) if include else
                self.entries and self.evaluation.fhir_rules and self.kept.is_built_under):
            return
        self.take_whole(reference, versions, include)
        if not reference.is_plain_code_reference:
            return
        code = decode_string(reference.code)
        for version in versions:
            if not include:
                if self.entries and reference.evaluation.can_view(version, reference):
                    self.remove(reference, version, code)
            elif self.reserves(version) and space_of(version, code) and reference.evaluation.can_view(
                    version, reference) and code in unheld_codes(version, holdable(spellings(code))):
                self.add(self.entry(version, code))
                reference.unresolved_reason = None

    def merge_versions(self):
        """
        With versionsMatch true, each code of a source once, in the newest version that holds it (rank_versions): the
        listed reserved codes ranked with the concept members of the same code (their ConceptMembership, after the
        build's dedupe), compared as each version compares codes and, for a stored row, as FHIR spells its code. A
        reserved code that a newer one or a newer concept member outranks goes; so does a concept member a newer
        reserved code outranks, and the concept, when it's a member in no other version.
        """
        from core.collections.models import ConceptMembership
        from core.sources.models import Source
        listed = [entry for entry in self.entries if entry.get('code') is not None]
        if self.versions_match != 'true' or not listed:
            return
        versions = self.versions_of(listed)
        codes = {entry['code'] for entry in listed}
        # every spelling in any case: each version's own comparison decides, once ranked (newest_of)
        forms = {form.lower() for code in codes for form in holdable(spellings(code))}
        memberships = list(ConceptMembership.objects.filter(
            In(Lower('concept__mnemonic'), forms), expansion_id=self.expansion.id).values_list(
                'id', 'concept_id', 'concept__mnemonic', 'source_version_id'))
        versions.update((version.id, version) for version in Source.objects.filter(
            id__in={row[3] for row in memberships} - set(versions)))
        winners = self.newest_of(versions, codes, memberships)
        self.entries = [entry for index, entry in enumerate(self.entries)
                        if entry.get('code') is None or entry.get('id') not in versions or
                        ('reserved', index) in winners]
        lost = {membership_id for membership_id, _, _, version_id in memberships
                if version_id in versions and ('member', membership_id) not in winners}
        if lost:
            concept_ids = {concept_id for membership_id, concept_id, _, _ in memberships if membership_id in lost}
            ConceptMembership.objects.filter(id__in=lost).delete()
            left = set(ConceptMembership.objects.filter(
                expansion_id=self.expansion.id, concept_id__in=concept_ids).values_list('concept_id', flat=True))
            if concept_ids - left:
                self.expansion.concepts.remove(*(concept_ids - left))

    def newest_of(self, versions, codes, memberships):
        """The candidates (('reserved', entry index) or ('member', membership id)) that hold each code of a source in
        its newest version: the listed reserved codes, and the concept members (memberships: (id, concept id, code as
        stored, source version id)), each as the listed code it is, as written, else as FHIR spells it"""
        from core.sources.models import Source
        rank = Source.rank_versions(list(versions.values()))

        def key(version, code):
            return version.repository_key, code.lower() if codes_ignore_case(version) else code

        def matched(version, mnemonic):
            return next((code for code in (mnemonic, fhir_spelling(mnemonic)) if any(
                key(version, code) == key(version, listed) for listed in codes)), mnemonic)
        candidates = [(versions.get(entry['id']), entry['code'], ('reserved', index))
                      for index, entry in enumerate(self.entries) if entry.get('code') is not None]
        candidates += [(versions[version_id], matched(versions[version_id], mnemonic), ('member', membership_id))
                       for membership_id, _, mnemonic, version_id in memberships if version_id in versions]
        newest = {}  # key: (rank, the candidate that holds it)
        for version, code, which in candidates:
            if version is not None and (key(version, code) not in newest or
                                        rank[version.id] < newest[key(version, code)][0]):
                newest[key(version, code)] = (rank[version.id], which)
        return {which for _, which in newest.values()}

    @staticmethod
    def entry_order(entry):
        """Where an entry goes among them: by source version, a version's entry for all of its reserved code spaces
        first, then by code. The references they come from are read in no order, which the database may change"""
        return entry.get('id') or 0, not entry.get('all'), entry.get('code') or ''

    def save(self):
        """The entries (merged with versionsMatch true, merge_versions), in their order (entry_order), written to the
        expansion when they changed"""
        self.merge_versions()
        self.entries = sorted(self.entries, key=self.entry_order)
        if self.entries != (self.expansion.reserved_codes or []):
            self.expansion.reserved_codes = self.entries
            self.expansion.save(update_fields=['reserved_codes', 'updated_at'])
