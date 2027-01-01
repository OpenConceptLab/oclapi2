"""
ValueSet $expand (SVCM ITI-97, FHIR R4's $expand), version-neutral: one page of the stored expansion of the value set
version the request names. core.fhir.adapters.r4 writes the answer as an R4 ValueSet.

- The value set: url (and valueSetVersion, or url|version) at the type level, or ValueSet/{id} at the instance level,
  resolved as $validate-code resolves it (core.fhir.ops.validate_code.value_set_version): a released version, the
  newest the caller is shown unless one is named (HEAD only when named); public only at /fhir/; at an owner base,
  private ones to those who may view them. One that doesn't resolve, or that the caller isn't shown, is a 422 not-found,
  the same for both.
- The expansion: the version's default stored expansion, read and never computed or saved, so a POST reads exactly as
  a GET does. A version without one, or whose expansion is still being computed, can't be expanded (422); so can't one
  whose references named a code system, value set, or pinned version of a concept or mapping OCL didn't hold when it
  was computed (422 not-found, as FHIR answers a value set that draws on an unknown code system, naming what wasn't
  found), because its stored expansion is incomplete. The 422 names what the base hides from the caller as it names
  what doesn't exist (as_shown): a value set it couldn't apply as it has no default expansion is one not found, and a
  pinned concept or mapping, or a filter, of a code system the caller isn't shown is that code system not found.
- Members: the expansion's concepts (not deleted) whose code system the caller is shown (core.fhir.resolve's
  viewable_rows), as ValueSet $validate-code counts them. A member of a code system the caller isn't shown leaves no
  trace: not in contains, total or used-codesystem, and no other statement runs.
- Each member: its code system (the canonical URL of the release it is reported in, else its repository's, else the
  repository's OCL path as a CodeSystem), its code as FHIR spells it, its display (with
  displayLanguage, its preferred name in that language when it has one), inactive when retired, its names as
  designations with includeDesignations, and the version: a live release the caller is shown that holds the member's
  row, the expansion's explicit pin first, then its evaluated pin, then the newest. A versioned-object row carries
  the concept's newest content, so it uses the newest holding release of another, not deleted, version, whatever the
  expansion pins. None without one, never HEAD or an unreleased version (as $validate-code answers). An expansion that
  keeps two versions of one code system apart (MemberVersions) has a member for each live release
  the caller is shown that selected a concept, reported in it; none for a concept only other releases selected; and
  one, reported as above, for a concept no release selected (HEAD did, or its version was deleted) and that has no
  member in such a release (its newest version, whatever activeOnly and filter then keep).
- Inputs: activeOnly leaves retired concepts out; filter keeps the concepts whose code (as FHIR spells it) or one of
  whose names has a word starting with each of the filter's words, ignoring case; offset and count page the members in a
  fixed order (count at most FHIR_EXPAND_MAX_COUNT, which is also the default); count=0 answers the total alone. total
  counts what activeOnly and filter keep. The inputs that shaped the answer are echoed in expansion.parameter, then each
  code system the members come from, with each version they are reported in, as used-codesystem. Every other R4 $expand
  input is one a stored expansion always satisfies (SATISFIED: OCL's expansions are flat, with no abstract codes), one
  supported only when false (ONLY_FALSE: an expansion has no definitions, and doesn't record which of its codes are
  post-coordinated), or a 400 not-supported naming it (NOT_SUPPORTED): an inline value set, a context, a date, code
  system versions and designations would each need an expansion computed for the request, and OCL serves the ones it
  stores. Names that aren't $expand inputs are ignored, as _format is. TerminologyCapabilities lists the value set's
  selectors, the inputs read and those satisfied (listed_parameters), so it changes as this contract does.
- Cost: a fixed number of queries whatever the size of the expansion; for members whose rows no release holds,
  links of each repository's newest live release the caller is shown are read as a set, then older holding releases
  probed per member only for those still unresolved. Full concepts and names are read for the page alone. A filtered
  expansion reads the ids of its matching members once. What each member is and is shown with come from one reading
  of its rows (Expander.rows), whose every lookup is by an index. One that keeps versions
  apart reads its members, and what selected each, once (Expander.entries), and everything comes from those. All queries
  within FHIR_SEARCH_TIMEOUT_MS together, past which the expansion is too costly (422), and of one snapshot of the
  database: what is saved meanwhile is in all of the answer or in none of it.
- A request that carries terminology resources (tx-resource, an inline valueSet) is answered by the request-scoped
  engine (core.fhir.engine.expand), which computes the expansion for the request; a url naming a stored value set that
  none of them has comes back here. Every other request is answered here, as before.
"""
import re
from collections import defaultdict, namedtuple
from functools import cached_property

from django.conf import settings
from django.db.models import BooleanField, Case, Exists, ExpressionWrapper, F, Func, IntegerField, JSONField, \
    OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, JSONObject
from django.db.models.lookups import Regex

from core.collections.constants import UNRESOLVED_RESOURCE_VERSION_TYPE, REFERENCE_VALUESET_NOT_EXPANDED, \
    UNRESOLVED_FILTER_TYPE, VERSION_CHECK_FAILED_TYPE
from core.collections.filters import codes_ignore_case
from core.collections.models import Collection, Expansion, ConceptMembership
from core.collections.utils import is_mapping
from core.common.constants import HEAD
from core.concepts.models import Concept, ConceptName
from core.fhir import outcomes
from core.fhir.constants import EXPANSION_TOO_COSTLY
from core.fhir.engine import operations as engine
from core.fhir.engine.context import StoredRepository
from core.fhir.engine.expand import ECHOED_EXTENSIONS
from core.fhir.ops.concepts import code_system, listed_concepts, listed_entry, stored_member, with_listed
from core.fhir.ops.validate_code import value_set_version
from core.fhir.resolve import first_held
from core.fhir.search import within_search_timeout
from core.value_sets.constants import RESOURCE_TYPE as VALUE_SET
from core.sources.models import Source

WORD = re.compile(r'\w+')
# an escape of an ASCII character that is no word character (not a letter, digit or _), matched ignoring case
NON_WORD_ESCAPE = '%(?:[01][0-9a-f]|2[0-9a-f]|3[a-f]|40|5[b-e]|60|7[b-f])'
# the escapes of one non-ASCII character as a stored code writes them, matched ignoring case: a well-formed UTF-8
# sequence of 2 to 4 bytes (Unicode's Table 3-7), else a single byte, which makes no character
NON_ASCII_CHARACTER = ('(?:%c[2-9a-f]|%d[0-9a-f])%[89ab][0-9a-f]'
                       '|(?:%e0%[ab][0-9a-f]|%e[1-9a-cef]%[89ab][0-9a-f]|%ed%[89][0-9a-f])%[89ab][0-9a-f]'
                       '|(?:%f0%[9ab][0-9a-f]|%f[1-3]%[89ab][0-9a-f]|%f4%8[0-9a-f])%[89ab][0-9a-f]%[89ab][0-9a-f]'
                       '|%[89a-f][0-9a-f]')
STORED = 'OCL serves the expansion it stores for the value set version'
VERSIONS = f'Choosing code system versions is not supported: {STORED}, made from the versions used-codesystem names.'
# A btree entry holds at most 2,704 bytes, so the covering index on names (concepts migration 0092) holds the names of
# at most this many bytes, and a small one (0093) finds the longer ones
INDEXED_NAME_BYTES = 2000
NOT_SUPPORTED = {  # R4 $expand inputs that need an expansion computed for the request
    'valueSet': f'An inline valueSet is not supported: {STORED}, named by url.',
    'context': 'The context parameter is not supported.',
    'contextDirection': 'The contextDirection parameter is not supported.',
    'date': f'An expansion as of a date is not supported: {STORED}.',
    'designation': 'Choosing designations is not supported: includeDesignations includes every name.',
    'exclude-system': f'Excluding a code system is not supported: {STORED}.',
    'system-version': VERSIONS,
    'check-system-version': VERSIONS,
    'force-system-version': VERSIONS,
}
ONLY_FALSE = {  # boolean R4 $expand inputs supported when false
    'includeDefinition': 'Definitions are not included in an expansion.',
    'excludePostCoordinated': f'Excluding post-coordinated codes is not supported: {STORED}, which does not record '
                              'which of its codes are post-coordinated.',
}
SATISFIED = ('excludeNested', 'excludeNotForUI')  # booleans every stored expansion meets
SELECTORS = ('url', 'valueSetVersion')  # what names the value set at the type level (value_set_version)
READ = ('filter', 'displayLanguage', 'includeDesignations', 'activeOnly', 'offset', 'count')  # what Inputs reads
# What a request that carries terminology resources can also give: the request-scoped engine (core.fhir.engine) reads
# them, for the value sets and code systems the request carries
ENGINE_READ = (
    'tx-resource', 'valueSet', 'system-version', 'check-system-version', 'force-system-version',
    'default-valueset-version', 'includeDefinition', 'property', 'designation')
# a reference an expansion couldn't resolve, by its type: (message id, message) without and with a version named. A
# pinned concept or mapping (reference.resource_version) gets OCL's own ids: HL7's have none for a version of a
# concept, or for a mapping
UNRESOLVED = {
    'concept': (
        ('OCL_UNKNOWN_CONCEPT_EXP', "The concept '{url}' could not be found, so the value set cannot be expanded"),
        ('OCL_UNKNOWN_CONCEPT_VERSION_EXP',
         "The concept '{url}' version '{version}' could not be found, so the value set cannot be expanded")),
    'mapping': (
        ('OCL_UNKNOWN_MAPPING_EXP', "The mapping '{url}' could not be found, so the value set cannot be expanded"),
        ('OCL_UNKNOWN_MAPPING_VERSION_EXP',
         "The mapping '{url}' version '{version}' could not be found, so the value set cannot be expanded")),
    'reference.valueset': (
        ('VS_EXP_IMPORT_UNK', "Unable to find included value set '{url}'"),
        ('VS_EXP_IMPORT_UNK_PINNED', "Unable to find included value set '{url}' version '{version}'")),
    'system': (
        ('UNKNOWN_CODESYSTEM_EXP',
         "A definition for CodeSystem '{url}' could not be found, so the value set cannot be expanded"),
        ('UNKNOWN_CODESYSTEM_VERSION_EXP',
         "A definition for CodeSystem '{url}' version '{version}' could not be found, so the value set cannot be "
         "expanded")),
}


def listed_parameters():
    """
    The inputs TerminologyCapabilities lists in expansion.parameter (core.fhir.capabilities): those that name the
    value set, those that shape the answer, those every stored expansion meets, and those the engine reads, while
    FHIR_WORKSPACE_TOGGLE is on. Not ONLY_FALSE's for a stored expansion, nor NOT_SUPPORTED's, unless the engine reads
    them.
    """
    return sorted({*SELECTORS, *READ, *SATISFIED, *(ENGINE_READ if engine.workspace_on() else ())})


class Inputs:  # pylint: disable=too-few-public-methods
    """$expand's inputs other than the value set, read and checked before anything is: the echo is what was given."""

    def __init__(self, parameters):
        for name, message in NOT_SUPPORTED.items():
            if name in parameters:
                raise outcomes.NotSupportedError(message, expression=name)
        for name, message in ONLY_FALSE.items():
            if parameters.boolean(name):
                raise outcomes.NotSupportedError(message, expression=name)
        for name in SATISFIED:
            parameters.boolean(name)  # either value is met; one that isn't a boolean is still a 400
        self.filter = parameters.text('filter')
        self.language = parameters.text('displayLanguage')
        self.designations = parameters.boolean('includeDesignations')
        self.active_only = parameters.boolean('activeOnly')
        self.offset = parameters.whole_number('offset')
        count = parameters.whole_number('count')
        self.count = settings.FHIR_EXPAND_MAX_COUNT if count is None else min(count, settings.FHIR_EXPAND_MAX_COUNT)
        self.echo = [item for item in (
            ('filter', 'valueString', self.filter),
            ('displayLanguage', 'valueCode', self.language),
            ('includeDesignations', 'valueBoolean', self.designations),
            ('activeOnly', 'valueBoolean', self.active_only),
            ('offset', 'valueInteger', self.offset),
            ('count', 'valueInteger', None if count is None else self.count),
        ) if item[2] is not None]


def escapes(char):
    """A character percent-encoded, as OCL stores it in a code: %XX for each of its UTF-8 bytes."""
    return ''.join(f'%{byte:02X}' for byte in char.encode())


def spelled(word):
    """
    A regex, matched ignoring case, for `word` as a stored code may spell it: each character as itself, or as the
    escapes of itself or of its other case (é: é, %C3%A9 or %C3%89). \\w characters need no escaping in a regex.
    """
    spellings = (dict.fromkeys([char, *(escapes(case) for case in (char, char.lower(), char.upper())
                                        if len(case) == 1)]) for char in word)
    return ''.join(f"(?:{'|'.join(spelling)})" for spelling in spellings)


class NonWordBefore(Func):  # pylint: disable=abstract-method
    """
    Whether, somewhere in the code, a non-ASCII character's escapes stand right before `spelling` (a word, spelled) and
    that character is no word character: a well-formed UTF-8 sequence, decoded, for a character Postgres doesn't count
    as a letter, digit or _; or a single byte, which makes no character (FHIR's decoding spells it U+FFFD). A regex
    takes the longest match where it starts, so a character's escapes are matched whole.
    """
    template = (
        "EXISTS (SELECT FROM regexp_matches(%(expressions)s, 'gi') AS characters (escapes) WHERE CASE WHEN "
        "length(escapes[1]) = 3 THEN true ELSE convert_from(decode(regexp_replace(escapes[1], '[^0-9A-Fa-f]', '', "
        "'g'), 'hex'), 'UTF8') COLLATE \"default\" !~ '[[:alnum:]_]' END)")
    output_field = BooleanField()

    def __init__(self, spelling):
        super().__init__(F('mnemonic'), Value(f'(?:{NON_ASCII_CHARACTER})(?={spelling})'))


def code_has_word(word):
    """
    Whether a member's code, as FHIR spells it (core.fhir.ops.concepts.fhir_code decodes OCL's percent-encoding), has
    a word starting with `word`, ignoring case, by the rule filter applies to names (Postgres's \\m: a word character
    is a letter or digit of any script, or _). The stored code is matched a whole character at a time, never from inside
    an escape. A word starts there:
    - in a code with no escape, where \\m says; so too for a word that doesn't start with a word character (filter's
      words are Python's \\w+, which counts a few characters more, ² for one): \\m starts no word with one;
    - at its start, or after a character that is no word character: written as itself, as an ASCII escape, or a % that
      starts no escape;
    - after a non-ASCII character's escapes, when that character, decoded, is no word character (NonWordBefore).
    Each branch is tried only when the ones before it haven't decided, so a code without the word in any spelling costs
    one regex, and one without escapes the regex names get.
    """
    spelling = spelled(word)
    return Case(
        When(~Q(mnemonic__contains='%') | ~Q(Regex(Value(word), '^[[:alnum:]_]')),
             then=ExpressionWrapper(Q(mnemonic__iregex=rf'\m{word}'), output_field=BooleanField())),
        When(~Q(mnemonic__iregex=spelling), then=False),
        When(mnemonic__iregex=rf'(?:^|[^[:alnum:]_%]){spelling}', then=True),
        When(mnemonic__iregex=rf'{NON_WORD_ESCAPE}{spelling}', then=True),
        When(mnemonic__iregex=rf'%(?![0-9a-f]{{2}}){spelling}', then=True),
        When(mnemonic__iregex=rf'%[89a-f][0-9a-f]{spelling}', then=NonWordBefore(spelling)),
        default=False, output_field=BooleanField())


def name_has_word(word):
    """
    Whether one of a member's names has a word starting with `word`, ignoring case (Postgres's \\m). Matched in two
    halves, names of at most INDEXED_NAME_BYTES and longer ones, so that each half is answered by an index instead of
    reading every member's names from the table.
    """
    names = ConceptName.objects.annotate(
        name_bytes=Func('name', function='OCTET_LENGTH', output_field=IntegerField())
    ).filter(concept_id=OuterRef('id'), name__iregex=rf'\m{word}')
    return Exists(names.filter(name_bytes__lte=INDEXED_NAME_BYTES)) | Exists(
        names.filter(name_bytes__gt=INDEXED_NAME_BYTES))


def expand(parameters, resolver, instance_id=None):
    """Expand the named value set for the resolver's base and caller: the engine's expansion for a request that carries
    terminology resources, unless the value set it names is a stored one."""
    if not instance_id and engine.takes(parameters, resolver, 'ValueSet', [parameters.get('url')], inline='valueSet'):
        engine_answer = engine.run_expand(parameters, resolver)
        if not isinstance(engine_answer, StoredRepository):
            return engine_answer
        parameters = engine.for_stored_path(parameters, engine_answer, 'valueSetVersion')
    engine.refuse_supplements_on_stored(parameters)
    inputs = Inputs(parameters)
    if not instance_id and not parameters.text('url'):
        raise outcomes.InvalidError('url is required: the value set to expand.', expression='url')
    return within_search_timeout(
        lambda: Expander(parameters, inputs, resolver, instance_id).answer(), EXPANSION_TOO_COSTLY, snapshot=True,
        parallel_hash=False)  # over a large expansion they'd take tens of megabytes of shared memory a request


def stored_expansion(value_set, resolver):
    """
    The value set version's default stored expansion, when it is one that can be served; else the 422 why not, as the
    request's base (the resolver's) shows it to its caller (first_shown).
    """
    name = f'{value_set.canonical_url or value_set.uri}|{value_set.version}'
    expansion = Expansion.objects.filter(uri=value_set.expansion_uri).only(
        'id', 'uri', 'created_at', 'is_processing', 'build_failed_at', 'unresolved_repo_versions',
        'versions_apart').first() if value_set.expansion_uri else None
    if expansion is None:
        raise outcomes.InvalidError(
            f'The value set {name} has no stored expansion, so it cannot be expanded.', tx_issue_type='vs-invalid',
            status_code=422)
    if expansion.is_processing:
        raise outcomes.ProcessingError(f'The expansion of the value set {name} is being computed: try again shortly.')
    if expansion.build_failed_at:
        raise outcomes.ProcessingError(
            f'The expansion of the value set {name} failed to build, so it may be incomplete: re-evaluate it.')
    if expansion.unresolved_repo_versions:
        entry = first_shown(expansion, value_set, resolver, zip(
            expansion.get_unresolved_repo_versions_for(resolver.user), expansion.unresolved_repo_versions))
        if entry is not None:
            raise unresolved(entry, value_set)
    return expansion


def first_shown(expansion, value_set, resolver, entries):
    """
    The first of the value set version's expansion's unresolved `entries` ((as OCL gives it to the caller, as recorded)
    for each) as the request's base shows it to the caller (as_shown), past those it leaves no trace of; None when none
    is left.
    """
    shown = (as_shown(entry, recorded, expansion, value_set, resolver) for entry, recorded in entries)
    return next((entry for entry in shown if entry is not None), None)


def as_shown(entry, recorded, expansion, value_set, resolver):  # pylint: disable=too-many-arguments
    """
    An unresolved entry of the value set version's expansion, as OCL gives it to the caller
    (Expansion.get_unresolved_repo_versions_for) and as the expansion `recorded` it, as the request's base shows it, so
    that its 422 reads the same for what the base hides from the caller as for what doesn't exist; None for one it
    leaves no trace of:
    - a failed version check of a code system version the base doesn't show the caller leaves no trace, whatever
      route it came by: the reference kept its members, which are hidden too. Its version is the one it used, by the id
      OCL recorded (not by its URL and label, which another repository's version may share, or a HEAD that has moved
      may no longer resolve); one recorded without it is shown to no one;
    - one recorded through value set versions the base doesn't show the caller keeps only its type, as OCL's own
      reading leaves one for a reader who can't view its route (and keeps the ids OCL records from the entry it gives);
    - a value set that couldn't be applied keeps why only when the base shows the caller each version of it the
      expansion recorded that its URL may name (Expansion.get_recorded_valueset_versions); else it answers as one
      not found;
    - a pinned concept or mapping, or a filter, of a reference whose code system (as it resolves now) the base doesn't
      show the caller, for any of the version's references with that expression, answers as that code system not
      found: the entry the expansion records first for a code system that doesn't exist.
    At /fhir/ only public content is shown, whatever the caller's access to private content elsewhere.
    """
    kind = entry.get('type')
    if kind == VERSION_CHECK_FAILED_TYPE and not resolver.viewable_rows(Source).filter(
            id=recorded.get('version_id')).exists():
        return None
    route = set(recorded.get('via_versions') or [])
    if route and resolver.viewable_rows(Collection).filter(id__in=route).count() < len(route):
        return {'type': kind}
    if kind == 'reference.valueset' and entry.get('reason'):
        ids = {version.id for version in expansion.get_recorded_valueset_versions(entry)} if expansion is not None \
            else set()
        if not ids or resolver.viewable_rows(Collection).filter(id__in=ids).count() < len(ids):
            return {key: value for key, value in entry.items() if key != 'reason'}
    elif kind in (UNRESOLVED_RESOURCE_VERSION_TYPE, UNRESOLVED_FILTER_TYPE):
        for reference, system in value_set.get_reference_systems(entry.get('url')):
            if not (system and resolver.viewable_rows(Source).filter(id=system.id).exists()):
                return {'url': reference.system, 'namespace': reference.resolution_namespace,
                        'version': reference.version, 'type': 'reference.system'}
    return entry


def unresolved(reference, value_set):
    """
    The 422 not-found for the first reference an expansion of the value set version couldn't resolve: a value set; a
    pinned concept or mapping, as the version's references that pinned it are (their type, else their expression, as
    the expansion evaluated them) when they agree, else as the expression reads; else a code system.
    """
    url, version = reference.get('url') or '', reference.get('version') or None
    kind = reference.get('type')
    if kind == UNRESOLVED_RESOURCE_VERSION_TYPE:
        kinds = {pinned.is_mapping for pinned in value_set.references.filter(
            expression=url, resource_version=version).only('reference_type', 'expression')}
        kind = 'mapping' if (kinds.pop() if len(kinds) == 1 else is_mapping(url)) else 'concept'
    if kind == UNRESOLVED_FILTER_TYPE:
        unapplied = ', '.join(
            f"property '{entry.get('property')}' op '{entry.get('op')}'" for entry in reference.get('filter') or [])
        return outcomes.FhirError(
            f"The filter of the reference '{url}' could not be applied ({unapplied}), so the value set cannot be "
            "expanded", tx_issue_type='vs-invalid', message_id='OCL_VS_EXP_FILTER_NOT_APPLIED', status_code=422)
    if kind == 'reference.valueset' and reference.get('reason') == REFERENCE_VALUESET_NOT_EXPANDED:
        return outcomes.FhirError(
            f"The included value set '{url}' has no default expansion, so it could not be applied and the value set "
            "cannot be expanded", tx_issue_type='vs-invalid', message_id='OCL_VS_EXP_IMPORT_NOT_EXPANDED',
            status_code=422)
    message_id, message = UNRESOLVED.get(kind, UNRESOLVED['system'])[bool(version)]
    return outcomes.NotFoundError(message.format(url=url, version=version), tx_issue_type='not-found',
                                  message_id=message_id, status_code=422)


# A row of an expansion: root and parent are its versioned object's id and its repository's, url and uri the latter's
Row = namedtuple('Row', 'id root parent retired url uri release', defaults=(None,) * 4)


class Expander:
    """One $expand: the value set version, its stored expansion, and the members the caller is shown."""

    def __init__(self, parameters, inputs, resolver, instance_id):
        self.inputs = inputs
        self.value_set = value_set_version(parameters, resolver, instance_id)
        self.expansion = stored_expansion(self.value_set, resolver)
        self.resolver = resolver
        self.ignoring_case = set()  # the systems of the page's members whose codes match ignoring case
        # whether the value set may list codes with details (listed_concepts): one created through FHIR
        self.lists_details = getattr(self.value_set, 'collection_type', None) == VALUE_SET

    @cached_property
    def shown_versions(self):
        """{id: its release ({version, url}), or None when it isn't a live one} of each active version the caller is
        shown of the code systems the expansion's concepts are of: only those hold them. Read once, so no other
        statement works out what they're shown for each member"""
        parents = Concept.objects.filter(expansion_set=self.expansion.id, is_active=True).values('parent_id').distinct()
        # an array, which Postgres reads once, whatever it expects of the expansion
        of_members = Func(F('id'), Subquery(parents), template='%(expressions)s)', arg_joiner=' = ANY (ARRAY',
                          output_field=BooleanField())
        shown = self.resolver.viewable_rows(Source).filter(Exists(Source.objects.filter(
            of_members, mnemonic=OuterRef('mnemonic')).filter(
            Q(organization_id=OuterRef('organization_id')) | Q(user_id=OuterRef('user_id')))), is_active=True)
        # never empty (no id is -1), so the statements that take them keep their shape
        return {-1: None} | {
            version_id: {'version': version, 'url': url} if released and not retired and version != HEAD else None
            for version_id, released, retired, version, url in shown.order_by('id').values_list(
                'id', 'released', 'retired', 'version', 'canonical_url')}

    def shown_rows(self):
        """The expansion's concepts the caller is shown: not deleted, of a code system they are shown, in a version of
        it they are shown. Its members, unless it keeps versions apart: then `entries`"""
        return Concept.objects.filter(
            self.resolver.shown_members(list(self.shown_versions)), expansion_set=self.expansion.id, is_active=True)

    def members(self):
        """The expansion's concepts that are its members for the caller, for a look at some of them: each looked at is
        checked by itself, without reading the others. The whole of it is read with `rows` and `entries`"""
        rows = Concept.objects.filter(self.resolver.shown_concepts(), expansion_set=self.expansion.id, is_active=True)
        return rows.filter(self.resolver.selected_shown(OuterRef('id'), self.expansion.id)) if \
            self.expansion.versions_apart else rows

    def matching(self):
        """The ids of the shown rows activeOnly and filter keep, in a fixed order."""
        kept = sorted(row.id for row in self.rows if not (self.inputs.active_only and row.retired))
        words = WORD.findall(self.inputs.filter or '')
        if not words:
            return kept
        named = Concept.objects.filter(expansion_set=self.expansion.id, is_active=True)
        # \m: a word starts here; \w characters need no escaping in a regex
        for word in words:
            named = named.filter(Q(code_has_word(word)) | name_has_word(word))
        named = set(named.values_list('id', flat=True))
        return [member for member in kept if member in named]

    def live_releases(self):
        """The active, non-retired releases the caller is shown, never HEAD."""
        return self.resolver.viewable_rows(Source).filter(
            is_active=True, released=True, retired=False).exclude(version=HEAD)

    def release(self):
        """
        The live release the caller is shown that holds the member's row, as {version, url}: explicit pin first,
        then evaluated, then newest by source id; None without one. The newest lookup runs only when no pin holds it.
        """
        links = Concept.sources.through.objects.filter(
            source_id__in=self.live_releases().values('id'), concept_id=OuterRef('id'))
        explicit, evaluated = (
            versions.through.objects.filter(expansion_id=self.expansion.id).values('source_id')
            for versions in (Expansion.explicit_source_versions, Expansion.evaluated_source_versions))
        pinned = links.filter(Q(source_id__in=explicit) | Q(source_id__in=evaluated)).annotate(explicit=Case(
            When(source_id__in=explicit, then=Value(1)), default=Value(0), output_field=IntegerField())).order_by(
            '-explicit', '-source_id')
        return Coalesce(*(Subquery(holding.annotate(
            release=JSONObject(version='source__version', url='source__canonical_url')).values('release')[:1],
            output_field=JSONField()) for holding in (pinned, links.order_by('-source_id'))),
            output_field=JSONField())

    def pinned_versions(self):
        """(ids of the live releases the caller is shown that the expansion pins explicitly, ids of those it evaluated
        as pinned), one statement: an expansion has a few. A pin of one the caller isn't shown leaves no trace"""
        relations = {'explicit': Expansion.explicit_source_versions, 'evaluated': Expansion.evaluated_source_versions}
        pins = (relation.through.objects.filter(expansion_id=self.expansion.id).annotate(
            kind=Value(kind)).values_list('kind', 'source_id') for kind, relation in relations.items())
        found = {'explicit': [-1], 'evaluated': [-1]}  # (-1 as in shown_versions)
        for kind, source_id in next(pins).union(*pins, all=True):
            if self.shown_versions.get(source_id):
                found[kind].append(source_id)
        return found['explicit'], found['evaluated']

    def releases(self, rows):
        """
        {member id: release} of members, each a Row, its release a direct one.
        Members held by releases keep their direct release. A versioned-object member carries its concept's newest
        content, so it uses the newest live release the caller is shown that holds an active version, ignoring pins.
        Only a repository's own releases hold its concepts' versions, so a match in its newest visible live release
        is also the newest holding release. Those releases are found first, then their links to the versions of the
        members without one, as a set; any still unresolved use a correlated newest lookup, restricted to their member
        ids. Every member remains a key, with None if no release holds it.
        """
        rows = list(rows)
        found = {row.id: row.release for row in rows}
        missing = {row.id: (row.root, row.parent) for row in rows if row.release is None}
        if not missing:
            return found
        newest = self.live_releases().filter(mnemonic=OuterRef('mnemonic')).filter(
            Q(organization_id=OuterRef('organization_id')) | Q(user_id=OuterRef('user_id'))).order_by('-id')
        newest = Source.objects.filter(id__in={parent for _, parent in missing.values()}).annotate(
            newest=Subquery(newest.values('id')[:1])).values_list('newest', flat=True)
        held = dict(Concept.sources.through.objects.filter(
            source_id__in=self.live_releases().filter(id__in=[version for version in newest if version]).values('id'),
            concept__is_active=True,
            concept__versioned_object_id__in={root for root, _ in missing.values() if root}).annotate(
            release=JSONObject(version='source__version', url='source__canonical_url')).values_list(
            'concept__versioned_object_id', 'release'))
        for member, (root, _) in list(missing.items()):
            if root in held:
                found[member] = held[root]
                del missing[member]
        if missing:
            holding = Concept.sources.through.objects.filter(
                source_id__in=self.live_releases().values('id'), concept__is_active=True,
                concept__versioned_object_id=OuterRef('versioned_object_id')).order_by('-source_id')
            found.update(Concept.objects.filter(id__in=list(missing)).annotate(release=Subquery(holding.annotate(
                release=JSONObject(version='source__version', url='source__canonical_url')).values('release')[:1],
                output_field=JSONField())).values_list('id', 'release'))
        return found

    @cached_property
    def rows(self):
        """Each shown row, a Row. Its release is the one release() picks: an explicit pin, an evaluated one, the
        newest"""
        explicit, evaluated = self.pinned_versions()
        live = [version for version, release in self.shown_versions.items() if release] or [-1]
        picks = (first_held(newest=True, source_id__in=versions) for versions in (explicit, evaluated, live))
        return [Row(*row[:-3], self.shown_versions.get(next(filter(None, row[-3:]), None)))
                for row in self.shown_rows().order_by().values_list(
                    'id', 'versioned_object_id', 'parent_id', 'retired', 'parent__canonical_url', 'parent__uri',
                    *picks)]

    @cached_property
    def selected_releases(self):
        """{source version id: release} of the live releases the caller is shown that selected any of the expansion's
        rows, where it keeps versions apart"""
        return dict(self.live_releases().filter(id__in=self.memberships().values('source_version_id')).annotate(
            release=JSONObject(version='version', url='canonical_url')).values_list('id', 'release'))

    def memberships(self):
        return ConceptMembership.objects.filter(expansion_id=self.expansion.id)

    @cached_property
    def entries(self):
        """
        An expansion that keeps versions apart: one entry for each concept the caller is shown and each live release
        they're shown that selected it; none for a concept only other releases selected; and one for a concept no
        release they're shown selected (HEAD did, beside releases they aren't shown or none, or its version was
        deleted: FhirResolver.selected_at_head), by its newest version, reported as any other member is. (concept id,
        source version id or None) in a fixed order, before activeOnly and filter. None for any other expansion.

        The rows and what selected them are read in one plain statement each, and compared here. In SQL each row would
        be compared with the others, which takes a large expansion longer than a request may. They're of one snapshot
        (expand): a row read without what selected it would be listed as HEAD's. Which versions the caller isn't shown
        selected a row changes no statement.
        """
        if not self.expansion.versions_apart:
            return None
        live = set(self.selected_releases)
        heads, shown = (
            set(versions.filter(id__in=self.memberships().values('source_version_id')).values_list('id', flat=True))
            for versions in (Source.objects.filter(version=HEAD), self.resolver.viewable_rows(Source).filter(
                is_active=True).exclude(version=HEAD)))
        selected = defaultdict(set)  # read after the versions: one deleted meanwhile takes its memberships with it
        for concept_id, version_id in self.memberships().values_list('concept_id', 'source_version_id'):
            selected[concept_id].add(version_id)
        entries, released, newest = [], set(), {}
        for concept_id, versioned_object_id, *_ in self.rows:
            picked, root = selected[concept_id], versioned_object_id or concept_id
            if picked & live:
                released.add(root)
                entries += [(concept_id, version_id) for version_id in picked & live]
            elif not picked & shown and (not picked or picked & heads):
                newest[root] = max(concept_id, newest.get(root, concept_id))
        entries += [(concept_id, None) for root, concept_id in newest.items() if root not in released]
        return sorted(entries, key=lambda entry: (entry[0], entry[1] or 0))

    def used(self):
        """Each code system and release of all members, including those held only in other versions: system|version."""
        if self.entries is None:
            releases = self.releases(self.rows)
            used = {code_system(row.url, row.uri, releases[row.id]) for row in self.rows}
        else:
            parents = {row.id: (row.url, row.uri) for row in self.rows}
            unselected = {member for member, version_id in self.entries if version_id is None}
            releases = self.releases(row for row in self.rows if row.id in unselected)
            used = {code_system(*parents[member], self.selected_releases.get(version_id) or releases[member])
                    for member, version_id in self.entries}
        return sorted(f'{system}|{version}' if version else system for system, version in used)

    def page(self, ids, entries=None):
        """
        The members `ids` names (the page offset and count chose), in a fixed order, with what each is shown with.
        Releases, concepts and names are read for the page's members alone, however deep the offset. `entries`: for an
        expansion that keeps versions apart, the page's entries (Expander.entries), one member each.
        """
        page = Concept.objects.filter(id__in=ids)
        concepts = page.annotate(release=self.release()).select_related('parent').only(
            'id', 'mnemonic', 'retired', 'parent_id', 'versioned_object_id', 'parent__canonical_url', 'parent__uri',
            'parent__default_locale', 'parent__supported_locales', 'parent__case_sensitive',
            'parent__version').prefetch_related(
                'names').order_by('id')
        releases = self.releases(
            Row(concept.id, concept.versioned_object_id, concept.parent_id, release=concept.release)
            for concept in concepts)

        def member(concept, release):
            parent = concept.parent
            system, version = code_system(parent.canonical_url, parent.uri, release)
            if self.lists_details and codes_ignore_case(parent):  # how with_listed matches a listed code
                self.ignoring_case.add(system)
            return stored_member(concept, system, version, self.inputs.language, self.inputs.designations)
        if entries is None:
            return [member(concept, releases[concept.id]) for concept in concepts]
        by_id = {concept.id: concept for concept in concepts}
        return [member(by_id[concept_id], self.selected_releases.get(version_id) or releases[concept_id])
                for concept_id, version_id in entries if concept_id in by_id]  # else deleted since they were read

    def answer(self):
        ids = self.matching()
        offset = self.inputs.offset or 0
        entries = self.entries
        if entries is not None:  # a member for each version that selected a concept
            kept = set(ids)
            entries = [entry for entry in entries if entry[0] in kept]
        total = len(ids if entries is None else entries)
        used = self.used()
        if not self.inputs.count:
            contains = []
        elif entries is not None:
            page = entries[offset:offset + self.inputs.count]
            contains = self.page({concept_id for concept_id, _ in page}, page) if page else []
        else:
            contains = self.page(ids[offset:offset + self.inputs.count])
        return {
            'value_set': self.value_set, 'identifier': self.expansion.uri, 'timestamp': self.expansion.created_at,
            'total': total, 'offset': offset, 'parameters': self.inputs.echo, 'used': used,
            'contains': self.with_listed(contains),
        }

    def with_listed(self, members):
        """
        The page's members with the value set's own entry for each code it lists (core.fhir.ops.concepts.with_listed):
        the extensions an expansion repeats on a code (ECHOED_EXTENSIONS), and with includeDesignations its
        designations after the concept's names, as $expand of a carried value set writes them (core.fhir.engine.expand).
        One query, for the page's codes (all listed codes when one of its code systems ignores case).
        """
        codes = None if self.ignoring_case else {member['code'] for member in members}  # any case: all of them
        listed = listed_concepts(self.value_set, codes) if members else {}
        return [with_listed(member, listed_entry(
            listed, member['system'], member['code'], member['version'], member['system'] in self.ignoring_case),
            self.inputs.designations, ECHOED_EXTENSIONS) for member in members] if listed else members
