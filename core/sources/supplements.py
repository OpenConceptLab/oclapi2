"""
Code system supplements in OCL's model: a supplement is a source with content_type supplement, whose `supplements`
names the code system it supplements (its canonical URL, optionally |version), and whose concepts add to that code
system's concepts of the same code: names, descriptions and extras, never codes.

- Finding them (OpenConceptLab/ocl_issues#3033 D1): by the canonical URL of the code system they supplement
  (find_supplements, on the source_supplements_base index).
- The versions one applies to (D2): every version when `supplements` names none; else the versions its |version names,
  as a version or a wildcard (core.common.versions), never HEAD (applies_to).
- Which apply to a code system version: those an expansion evaluation is told of, by its request (named) and by the
  collection version it evaluates (declared, D10), and those it applies by default (ExpansionEvaluation.supplements_for,
  under FHIR's rules only).
- One merged view of a concept (D5): its own names, descriptions and extras, then each supplement's, each marked with
  the supplement version it came from (merge).
"""
from collections import namedtuple
from urllib.parse import quote, quote_plus, unquote

from django.db.models import F, Q
from django.db.models.functions import Lower

from core.common.constants import HEAD
from core.common.utils import split_canonical, decode_string, is_canonical_uri, version_matches, newest_version
from core.concepts.constants import ANY_LANGUAGE
from core.concepts.models import in_order
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT

NAMED, DECLARED, DEFAULT = 'named', 'declared', 'default'  # how a supplement applies (SupplementUse.how)


class SupplementNotFound(Exception):
    """A supplement named, or declared by a collection version, that can't be applied: none found by that canonical (and
    version), a source there that isn't a supplement, one the caller can't see, or one that applies to none of the code
    system versions used. Each says the same, so a hidden supplement reads as an unknown one (D9)."""

    def __init__(self, url):
        super().__init__(f'Required supplement not found: {url}')
        self.url = url


class SupplementUse(namedtuple('SupplementUse', 'version how')):
    """A supplement version applied, and how: NAMED, DECLARED or DEFAULT"""
    __slots__ = ()

    @property
    def url(self):
        return canonical_of(self.version)

    @property
    def label(self):
        return self.version.version

    def entry(self, base):
        """How an expansion records it applied to a code system version (Expansion.supplements_used)"""
        return {'url': self.url, 'version': self.label, 'id': self.version.id, 'base': base.id, 'how': self.how}


class Merged(namedtuple('Merged', 'item use')):
    """One item of a merged concept: a name, a description or an extra ((key, value)), and the SupplementUse it came
    from, None for the concept's own"""
    __slots__ = ()

    @property
    def any_language(self):
        """Whether it's a name or description with no language, valid in any language"""
        return getattr(self.item, 'locale', None) == ANY_LANGUAGE


MergedConcept = namedtuple('MergedConcept', 'concept code names descriptions extras')


def canonical_of(version):
    """A repository version's canonical URL: its own, else its repository's (a release written before its HEAD had
    one), as FHIR names it"""
    return version.canonical_url or version.repository_canonical_url


def fhir_spelling(code):
    """A code as FHIR spells it: OCL may store one with reserved characters percent-encoded (ICD-11's ND53.Y&XK70)"""
    return unquote(code) if '%' in code else code


def spellings(code):
    """The forms OCL may store a code in: as given, as FHIR spells it, and percent-encoded (an escape's hex digits
    in either case, which a match ignoring case finds)"""
    spelled = fhir_spelling(code)
    # but one with a NUL (a decoded %00), which PostgreSQL can't hold or be asked for
    return {form for form in (code, spelled, quote(spelled, safe=''), quote(spelled)) if '\x00' not in form}


def pins_a_version(entry):
    """Whether a supplement named or declared names its version: url|version, or an OCL path to a version
    (/orgs/O/sources/S/1.0/)"""
    url, version = split_canonical(entry)
    path = url.split('?')[0].split('#')[0]  # as the resolver reads an OCL path: without a query
    return bool(version) or (not is_canonical_uri(url) and path.strip('/').count('/') >= 4)


def identity_of(supplement):
    """What tells one supplement from another, whatever URL names it: its canonical, else its repository"""
    return canonical_of(supplement) or f'repository:{supplement.versioned_object_id}'


def stored_version(version):
    """A version as the shared resolver is given it, to find the version as written: it decodes what it's given, so
    one that decoding would change (1.0.0+build) is given encoded"""
    return version if not version or decode_string(version) == version else quote_plus(version)


def supplemented(source):
    """(the canonical URL of the code system a supplement supplements, the version it's pinned to or None); (None,
    None) for a source that isn't a supplement"""
    if not source.is_supplement or not source.supplements:
        return None, None
    url, version = split_canonical(source.supplements)
    return url, version or None


def applies_to(supplement, base):
    """Whether a supplement version applies to a code system version: it supplements that code system, and it names
    no version of it, or one (a version or a wildcard) naming the base's version, which HEAD never is"""
    url, pin = supplemented(supplement)
    if not url or url != canonical_of(base):
        return False
    return not pin or (not base.is_head and version_matches(pin, base.version))


def find_supplements(base):
    """The supplement source versions (HEAD among them) of a code system version's canonical URL that apply to it,
    whoever may see them"""
    from core.sources.models import Source
    canonical = canonical_of(base)
    if not canonical:
        return []
    candidates = Source.objects.annotate(base_url=Source.supplements_base_expression()).filter(
        content_type=CONTENT_TYPE_SUPPLEMENT, base_url=canonical, is_active=True)
    return [supplement for supplement in candidates if applies_to(supplement, base)]


def newest_applying(supplement, base, can_view):
    """The newest release of a supplement's repository (by its version algorithm, else by creation, as
    get_newest_released_version ranks them) that applies to `base` and that can_view(version) allows, or None"""
    head = supplement if supplement.is_head else supplement.head
    if head is None:
        return None
    versions = [version for version in head.released_versions.filter(retired=False).exclude(
        version=HEAD).order_by('-created_at') if applies_to(version, base) and can_view(version)]
    algorithm = head.declared_version_algorithm
    if algorithm and versions:
        chosen = newest_version([version.version for version in versions], algorithm)
        return next(version for version in versions if version.version == chosen)
    return versions[0] if versions else None


def concepts_of(version):
    """A source version's concepts: in HEAD its HEAD rows, else the rows the version holds"""
    concepts = version.concepts.filter(is_active=True)
    return concepts.filter(id=F('versioned_object_id')) if version.is_head else concepts


def merge(concepts, uses, case_sensitive=True, codes_as_written=False, supplement_as_written=None):
    """
    {concept id: MergedConcept} of code system concepts (rows of one version) and the supplements applied to it
    (SupplementUse, in order): each concept's own names, descriptions and extras, then each supplement's for the same
    code (the newest row, if a supplement version holds more than one), in the order of `uses`. Codes OCL stores may be
    percent-encoded (spellings); those of content a request carries are as written: `codes_as_written` for the
    concepts, supplement_as_written(version) for a supplement's. A code matches the supplement's code as written, else
    as FHIR spells each (decoding only what OCL stored); when both are as written (A%26B is then not A&B), only as
    written. Ignoring case when the code system isn't case-sensitive. One query a supplement version.
    """
    def fold(code):
        return code if case_sensitive else code.lower()

    def spelled(code, as_written):
        return fold(code if as_written else fhir_spelling(code))

    concepts = list(concepts)
    merged = {concept.id: MergedConcept(
        concept, concept.mnemonic, [Merged(name, None) for name in in_order(concept.names)],
        [Merged(description, None) for description in in_order(concept.descriptions)],
        [Merged(item, None) for item in (concept.extras or {}).items()]) for concept in concepts}
    if not concepts:
        return merged
    forms = set().union(*(spellings(concept.mnemonic) for concept in concepts))
    for use in uses:
        literal = bool(supplement_as_written and supplement_as_written(use.version))
        written, by_spelling = {}, {}  # a code as written, and as FHIR spells it: the newest row with it
        # each form exactly, or ignoring case, as an escape's hex digits may be in either case
        for row in concepts_of(use.version).annotate(folded=Lower('mnemonic')).filter(
                Q(mnemonic__in=forms) | Q(folded__in={form.lower() for form in forms})).prefetch_related(
                    'names', 'descriptions').order_by('id'):
            written[fold(row.mnemonic)] = row
            by_spelling[spelled(row.mnemonic, literal)] = row
        for concept in concepts:
            row = written.get(fold(concept.mnemonic))
            if row is None and not (literal and codes_as_written):
                row = by_spelling.get(spelled(concept.mnemonic, codes_as_written))
            if row is not None:
                add_items(merged[concept.id], row, use)
    return merged


def add_items(merged, row, use):
    """A supplement concept's names, descriptions and extras added to a merged concept, each marked with its use"""
    merged.names.extend(Merged(name, use) for name in in_order(row.names))
    merged.descriptions.extend(Merged(description, use) for description in in_order(row.descriptions))
    merged.extras.extend(Merged(item, use) for item in (row.extras or {}).items())
