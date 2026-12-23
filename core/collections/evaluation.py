import math
import time
from contextlib import contextmanager

from django.db import connection, connections, transaction, OperationalError, DEFAULT_DB_ALIAS
from django.db.models import F
from django.db.models.functions import Lower
from django.db.models.lookups import In
from django.utils.functional import cached_property
from elastic_transport import ConnectionTimeout
from psycopg2 import errorcodes
from psycopg2.extensions import TRANSACTION_STATUS_INERROR

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.common.models import ReferenceResolution
from core.common.utils import is_canonical_uri, decode_string, drop_version, split_canonical
from core.side_effects import refusing_side_effects, refuse, DeadlineExceeded, current_deadline
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.users.constants import USER_OBJECT_TYPE


class EvaluationTooCostly(Exception):
    """A request-time evaluation ran out of time: its deadline passed, or the database cancelled a statement"""


class EvaluationUnavailable(Exception):
    """No request-time evaluation opens now (see link_sequence_usage)"""


# The link tables with 32-bit ids that a request-time evaluation, or content loaded for one, writes. A rollback gives
# back none of the ids it used, so each request advances their sequences for good.
LINK_SEQUENCE_TABLES = (
    'concepts_sources', 'mappings_sources', 'concepts_hierarchicalconcepts', 'collection_expansions_concepts',
    'collection_expansions_mappings', 'collections_referencedconcept', 'collections_referencedmapping',
    'collection_expansions_explicit_source_versions', 'collection_expansions_evaluated_source_versions',
    'collection_expansions_explicit_collection_versions', 'collection_expansions_evaluated_collection_versions')
# the share of a 32-bit id range at which request-time evaluations stop, leaving the rest to OCL's own writes. The
# check limits how far they go, not how fast: each uses as many ids as it writes rows. Bigint ids on these tables
# would make it unneeded.
LINK_SEQUENCE_LIMIT = 0.9
INT32_MAX = 2 ** 31 - 1
# how much longer than the time left a statement may be allowed: the statement timeout is set again only once the
# time left has dropped this far below the timeout last set, not before every statement
STATEMENT_TIMEOUT_MARGIN = 0.25  # seconds


def link_sequence_usage():
    """
    {link table: the share of its 32-bit id range its sequence has used}, for LINK_SEQUENCE_TABLES. A sequence never
    used has no last value: none used. None when this role may not read the sequence, which also hides its last
    value: unknown, so no request-time evaluation opens.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT tables.name, sequences.last_value, LEAST(sequences.max_value, %s), '
            "has_sequence_privilege(pg_get_serial_sequence(tables.name, 'id'), 'USAGE, SELECT') "
            'FROM unnest(%s::text[]) AS tables(name) JOIN pg_sequences sequences '
            "ON sequences.schemaname || '.' || sequences.sequencename = pg_get_serial_sequence(tables.name, 'id')",
            [INT32_MAX, list(LINK_SEQUENCE_TABLES)])
        return {
            table: (last_value or 0) / max_value if readable else None
            for table, last_value, max_value, readable in cursor.fetchall()}


@contextmanager
def refusing_on_commit():
    """This thread's database connection refuses on_commit hooks (core.side_effects.refuse) while it's open"""
    wrapper = connections[DEFAULT_DB_ALIAS]
    outer = wrapper.__dict__.get('on_commit')  # an enclosing evaluation's
    register = wrapper.on_commit

    def refusing(func, robust=False):
        if not refuse('on_commit hook', func):
            register(func, robust)
    wrapper.on_commit = refusing
    try:
        yield
    finally:
        if outer is None:
            del wrapper.on_commit  # the class's own again
        else:
            wrapper.on_commit = outer


class ExpansionEvaluation:
    """
    How one expansion is evaluated. A caller that passes none gets this default, which evaluates as OCL always has.

    fhir_rules: whether it follows the expansion rules FHIR's terminology operations need. None: OCL's toggle decides,
    read when first asked, so on one deployment a FHIR evaluation, which passes True, and an API request each get
    their own.

    resolution: the ReferenceResolution stored repositories resolve under; None for the default rules, which follow
    the version rules (wildcards, a declared version algorithm) when fhir_rules does. A resolution given decides its
    own version rules.

    caller: the user a request-time evaluation answers. What it resolves and what each reference finds is what they
    can view, not what the reference's collection's owner can. None, or an anonymous user: public content only.

    at_request_time() opens it for one request.

    codes: None, or the codes every reference evaluated under it is narrowed to, while narrowed_to() sets them. They're
    compared with concepts' codes as OCL stores them (a reference's own code decoded), so a caller with a code spelled
    otherwise gives each form OCL may store it in (FHIR's: core.fhir.ops.concepts.stored_codes).

    supplements: the code system supplements its request names (url or url|version). Under FHIR's rules they apply,
    with those a collection version declares and those it applies by default (supplements_for,
    core.sources.supplements).
    """
    is_request_time = False
    deadline = None  # time.monotonic() by which a request-time evaluation ends
    codes = None
    _folded = None  # its codes in lower case, while narrowed
    answers_caller = False  # while open at request time for its caller (at_request_time's for_caller)
    # the collection versions being evaluated under it, outermost first, as one's imports are (ValueSetImports)
    import_chain = ()
    has_default_supplements = False  # whether it may apply supplements nobody names or declares (default_supplements)

    def __init__(self, fhir_rules=None, resolution=None, caller=None, supplements=()):
        self._fhir_rules = fhir_rules
        self.resolution = resolution
        self.caller = caller if getattr(caller, 'is_authenticated', False) else None
        self.named_supplements = tuple(supplements or ())
        # (code system version id, collection version id): (the supplements applied, the entries named or declared that
        # applied)
        self.supplement_uses = {}
        # (entry named or declared, namespace): the supplement version it names, or None; who may see it is checked
        # after, so a viewer's key isn't needed
        self.found_supplements = {}
        self.own_expansion_ids = set()  # those built under it at request time (Expansion.build_at_request_time)
        self.viewable = {}  # (version class, version id, viewer key): what can_view answered while it's open
        # expansion id: (the version parameters, the codes it's narrowed to) it was built under at request time under it
        self.built = {}
        # (collection version id, parameters, the codes it's narrowed to): an import evaluated at request time under it
        self.imports = {}

    def has_own(self, klass, url):  # pylint: disable=unused-argument
        """
        Whether it resolves `url`, for a repository of `klass`, to content of its own ahead of OCL's stored content:
        none here; a subclass's own (a canonical a request carries). A stored expansion that used a repository at that
        URL, or couldn't resolve it, is evaluated again rather than read when imported (ValueSetImports).
        """
        return False

    @contextmanager
    def importing(self, chain):
        """While an import is evaluated under it: `chain`, the collection version ids being evaluated, outermost first,
        the import last, so an import leading back to one of them loops"""
        outer = self.import_chain
        self.import_chain = tuple(chain)
        try:
            yield
        finally:
            self.import_chain = outer

    @contextmanager
    def at_request_time(self, seconds=None, for_caller=True):
        """
        Open for one request: in a transaction rolled back when it closes, so nothing it writes is kept, with side
        effects refused (core.side_effects: tasks, cache and search index writes, and on_commit hooks, which the
        rollback would drop anyway) and one deadline, `seconds` from now, for all of it. Each statement may take only
        the time left, within STATEMENT_TIMEOUT_MARGIN (SET LOCAL statement_timeout, which the rollback undoes), loops
        check it (check_deadline), and so does closing. Running out raises EvaluationTooCostly, once rolled back. It
        evaluates only expansions built under it (Expansion.build_at_request_time), at once, unindexed, with no
        write-back, health marks or tasks, and in what its caller can view. It doesn't open (EvaluationUnavailable)
        once a link table's sequence reaches LINK_SEQUENCE_LIMIT, or can't be read. With no `seconds` it has no
        deadline of its own, as when an expansion built outside a request evaluates an import
        (ValueSetImports): one it opens within still applies. Not `for_caller`, it answers no caller, as when
        an expansion built outside a request evaluates in it only so that nothing is kept (that case too): what each
        reference finds is what its collection's owner can view, as outside a request, and nothing is hidden or
        refused for the caller.
        """
        outer = current_deadline()  # one this opens within: its own can't end later
        outer_answers = self.answers_caller
        built, imports = dict(self.built), dict(self.imports)  # what it builds while open is gone once it closes
        if seconds is None:
            self.deadline = outer
        else:
            self.deadline = time.monotonic() + seconds if outer is None else min(time.monotonic() + seconds, outer)
        try:
            with transaction.atomic(), refusing_side_effects(lambda: self.deadline), \
                    connection.execute_wrapper(self.within_deadline), refusing_on_commit():
                connection.evaluation_statement_timeout = None  # none set by an evaluation in this block yet
                self.viewable = {}  # read again for each request: access can change between them
                self.supplement_uses, self.found_supplements = {}, {}  # and so the supplements it applies
                near_limit = sorted(
                    table for table, used in link_sequence_usage().items()
                    if used is None or used >= LINK_SEQUENCE_LIMIT)
                if near_limit:
                    raise EvaluationUnavailable(
                        f"Link sequences near their 32-bit limit, or unreadable: {', '.join(near_limit)}")
                self.check_deadline()
                self.is_request_time, self.answers_caller = True, for_caller
                try:
                    yield self
                    self.check_deadline()
                finally:
                    self.is_request_time, self.answers_caller = False, outer_answers
                    transaction.set_rollback(True)
        except OperationalError as ex:
            if getattr(ex.__cause__, 'pgcode', None) != errorcodes.QUERY_CANCELED:
                raise
            raise EvaluationTooCostly() from ex
        except (DeadlineExceeded, ConnectionTimeout) as ex:  # a search index read out of time
            raise EvaluationTooCostly() from ex
        finally:
            self.deadline = None
            self.built, self.imports = built, imports

    def within_deadline(self, execute, sql, params, many, context):
        """
        An execute wrapper: the statement may take only the time left, within STATEMENT_TIMEOUT_MARGIN. The timeout is
        set again only once the time left has dropped that far below the one last set on the connection (by this
        evaluation or one open within it), or the time left is shorter. A savepoint's rollback, which can undo the
        last SET LOCAL, has it set again at the next statement. Not a savepoint's rollback or release, nor a statement
        in a failed transaction, which takes nothing else until rolled back, nor any while it has no deadline: they run
        as they are.
        """
        wrapper = context['connection']
        if isinstance(sql, str) and sql.startswith(('ROLLBACK TO SAVEPOINT', 'RELEASE SAVEPOINT')):
            if sql.startswith('ROLLBACK'):
                wrapper.evaluation_statement_timeout = None
            return execute(sql, params, many, context)
        if self.deadline is None or wrapper.connection.info.transaction_status == TRANSACTION_STATUS_INERROR:
            return execute(sql, params, many, context)
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise EvaluationTooCostly()
        timeout = getattr(wrapper, 'evaluation_statement_timeout', None) if self.knows_last_timeout(wrapper) else None
        if timeout is None or timeout > left + STATEMENT_TIMEOUT_MARGIN:
            self.set_statement_timeout(wrapper, math.ceil(left * 1000))
        return execute(sql, params, many, context)

    def knows_last_timeout(self, wrapper):
        """Whether every execute wrapper that runs before this one records the timeout it sets: an evaluation's, or one
        marked records_statement_timeout (FHIR's search timeout, core.fhir.search.within_search_timeout). Another may
        set one of its own before each statement"""
        for outer in wrapper.execute_wrappers:
            owner = getattr(outer, '__self__', None)
            if owner is self:
                return True
            if not isinstance(owner, ExpansionEvaluation) and not getattr(outer, 'records_statement_timeout', False):
                return False
        return False

    @staticmethod
    def set_statement_timeout(wrapper, milliseconds):
        """SET LOCAL statement_timeout to `milliseconds`, or keep a shorter one in effect (set around it, by an
        enclosing search or the server), in one statement: never longer"""
        with wrapper.connection.cursor() as cursor:  # the driver's own cursor, past the wrappers
            cursor.execute(
                "SELECT set_config('statement_timeout', applied::text, true), applied FROM ("
                "SELECT CASE WHEN setting::bigint > 0 THEN LEAST(%s, setting::bigint) ELSE %s END AS applied "
                "FROM pg_settings WHERE name = 'statement_timeout') AS in_effect", [milliseconds, milliseconds])
            applied = cursor.fetchone()[1]
        wrapper.evaluation_statement_timeout = applied / 1000

    def check_deadline(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise EvaluationTooCostly()

    @contextmanager
    def narrowed_to(self, codes):  # (None: not narrowed)
        """
        While open, each reference evaluated under it selects only its concepts with one of these codes, as if what it
        selects were then narrowed to them (CollectionReference.narrow_to_evaluation_codes; CodeReferenceBatch for a
        reference to one code), so asking whether a few codes are members never reads or writes the whole of a source.
        It never leaves out a member whose code is one of them as the reference compares codes. A reference with a
        cascade is evaluated whole, its value sets too, and what it reaches is narrowed. Where no one source says how
        to compare codes (a reference to one code, to value sets alone, what a cascade reaches, an exclusion), it keeps
        any case, so it may keep a member whose code differs only in case: the caller matches the case it means.
        """
        outer = self.codes, self._folded
        self.codes = None if codes is None else set(codes)
        self._folded = None if codes is None else {code.lower() for code in self.codes}
        try:
            yield self
        finally:
            self.codes, self._folded = outer

    def keeps_code(self, code):
        """Whether a reference to one code (decoded) is kept as it's narrowed (narrowed_to): it isn't narrowed, or the
        code is one of its codes, in any case"""
        return self.codes is None or code.lower() in self._folded

    def check_own(self, expansion):
        """At request time it evaluates only expansions built under it: a stored one's rows would be locked, and its
        members cleared, until it rolls back"""
        if self.is_request_time and expansion.id not in self.own_expansion_ids:
            raise ValueError(
                'At request time only an expansion built under the evaluation is evaluated (build_at_request_time)')

    def viewer(self, reference):
        """Who what a reference finds must be viewable by: its evaluator (CollectionReference.evaluator, its
        collection's owner), or at request time for its caller the caller"""
        return self.caller if self.answers_caller else reference.evaluator

    def can_view(self, version, reference=None):
        """Whether what's found in a repo version may reach whom it answers: the reference's viewer (viewer()), or
        with none the caller, read once per version and viewer. A subclass with content of its own can let its own
        versions through"""
        viewer_key = self.caller_key if reference is None else self.viewer_key(reference)
        key = (type(version).__name__, version.id, viewer_key)
        if key not in self.viewable:
            self.viewable[key] = version.can_be_viewed_by(self.caller if reference is None else self.viewer(reference))
        return self.viewable[key]

    def can_build(self, collection_version):
        """Whether a collection version may be built at request time: its caller can view it, as the API's views
        ask (has_view_access); with no caller to answer (at_request_time's for_caller), any its references reached as
        their collections' owners view them. A subclass with content of its own can let its own value sets through"""
        return not self.answers_caller or collection_version.has_view_access(self.caller)

    def hides(self, version):
        """At request time, whether a version the caller can't view is answered as one not found: it gives nothing,
        and the expansion records it as unresolved, not as a version it was evaluated in"""
        return self.answers_caller and bool(getattr(version, 'id', None)) and not self.can_view(version)

    def views_as_creator(self, version, reference):
        """Whether a reference's creator, who OCL evaluated it as before its collection's owner, can view a version,
        read once per version and creator"""
        creator_key = (USER_OBJECT_TYPE, reference.created_by_id) if reference.created_by_id else None
        key = (type(version).__name__, version.id, creator_key)
        if key not in self.viewable:
            self.viewable[key] = version.can_be_viewed_by(reference.created_by)
        return self.viewable[key]

    def viewer_key(self, reference):
        """viewer() as a key, None for anonymous, without loading it (CollectionReference.evaluator_key)"""
        return self.caller_key if self.answers_caller else reference.evaluator_key

    @property
    def caller_key(self):
        """Its caller as a viewer_key"""
        return (USER_OBJECT_TYPE, self.caller.id) if self.caller else None

    @cached_property
    def fhir_rules(self):
        if self._fhir_rules is None:
            return bool(Toggle.get(EXPANSION_FHIR_RULES_TOGGLE))
        return self._fhir_rules

    @property
    def knows_fhir_rules(self):
        """Whether asking fhir_rules reads nothing: its caller gave it, or it was read already"""
        return self._fhir_rules is not None or 'fhir_rules' in self.__dict__

    @property
    def narrowing(self):
        """The codes it is narrowed to (narrowed_to), as a key: None when it isn't"""
        return None if self.codes is None else frozenset(self.codes)

    def resolve(self, klass, url, namespace=None, version=None):
        """
        (repo version, registry entry) for what a reference, a value set or a system-version entry names, with the
        version apart from the URL (split_version). A subclass with content of its own answers for it here, before
        the shared resolver, which with the URL registry on answers a canonical with no registry entry as unresolved
        without asking its resolution. What a version found here may give is decided apart (can_view, hides).
        """
        return klass.resolve_reference_expression(
            url, namespace, version, resolution=self.resolution or EvaluationResolution(self))

    def repository_of(self, klass, url, namespace):
        """The key of the repository `url` names, whatever version it names (url|version, or in an OCL path); None when
        there's none"""
        url, _ = split_canonical(url)
        found, _ = self.resolve(klass, url, namespace)
        if not found.id and not is_canonical_uri(url):  # an OCL path naming a version that doesn't exist
            found, _ = self.resolve(klass, drop_version(url if url.endswith('/') else url + '/'), namespace)
        return found.repository_key if found.id else None

    def holds_apart(self, entry, version, namespace):
        """Whether a system-version entry naming a canonical URL resolved to another repository than its URL alone names
        (VersionRules.canonical_key). Only an evaluation with its own resolve() can; the shared resolver isn't asked"""
        from core.sources.models import Source
        if type(self).resolve is ExpansionEvaluation.resolve:
            return False
        url, _ = split_canonical(entry)
        return is_canonical_uri(url) and self.repository_of(Source, url, namespace) != version.repository_key

    # --- code system supplements (core.sources.supplements) ---
    def asks_supplements(self, collection_version=None):
        """Whether any supplement may apply under it: its request names one, the collection version declares one, or
        it applies some by default. Read before its rules, so an evaluation that meets none never reads OCL's toggle"""
        return bool(self.named_supplements or getattr(collection_version, 'declared_supplements', None) or
                    self.has_default_supplements)

    def supplements_for(self, base, collection_version=None):
        """
        The supplements (SupplementUse) that apply to a code system version under FHIR's rules, when it's evaluated or
        answered for `collection_version` (or for none): those its request names, then those the collection version
        declares, then those it applies by default (default_supplements), each only where it applies to that version
        (applies_to, D2). One version a supplement: the version named or declared, else the newest that applies.
        One that can't be found, or that the caller can't see, is left out (D9): require_applied says which named or
        declared ones are missing. None apply under OCL's own rules, nor to a supplement.
        """
        if not getattr(base, 'id', None) or base.is_supplement or not self.asks_supplements(collection_version) or \
                not self.fhir_rules:
            return []
        key = (base.id, getattr(collection_version, 'id', None))
        if key not in self.supplement_uses:
            self.supplement_uses[key] = self.choose_supplements(base, collection_version)
        return self.supplement_uses[key][0]

    def choose_supplements(self, base, collection_version):
        """supplements_for's choice, worked out: (the SupplementUses, the entries named or declared that applied)"""
        from core.sources import supplements
        chosen, applied = {}, set()  # a supplement's identity: (its use, whether the entry named its version)
        declared = getattr(collection_version, 'declared_supplements', None) or ()
        for how, entries, namespace in (
                (supplements.NAMED, self.named_supplements, None),
                (supplements.DECLARED, declared, self.declaring_namespace(collection_version) if declared else None)):
            for entry in entries:
                found = self.supplement_named(entry, base, collection_version, namespace)
                if found is None:
                    continue
                applied.add(entry)
                key, pinned = supplements.identity_of(found), supplements.pins_a_version(entry)
                if key not in chosen or (pinned and not chosen[key][1]):
                    chosen[key] = (supplements.SupplementUse(found, how), pinned)
        for found in self.default_supplements(base):
            key = supplements.identity_of(found)
            if key not in chosen and supplements.applies_to(found, base) and self.can_view_supplement(
                    found, collection_version):
                chosen[key] = (supplements.SupplementUse(found, supplements.DEFAULT), False)
        return [use for use, _ in chosen.values()], applied

    def supplement_named(self, entry, base, collection_version=None, namespace=None):
        """The version of a supplement named or declared (url or url|version, resolved in `namespace`) that applies to
        `base` and that its reader can see (can_view_supplement): the version named; else the one it resolves to, or
        failing that its newest release that does. None when there's none: nothing found, not a supplement, or none
        the reader can see that applies"""
        from core.sources.supplements import applies_to, newest_applying
        from core.sources.supplements import pins_a_version
        url, version = split_canonical(entry)
        key = (entry, namespace)
        if key not in self.found_supplements:
            found = self.resolve_supplement(url, version or None, namespace)
            self.found_supplements[key] = found if getattr(found, 'id', None) and getattr(
                found, 'is_supplement', False) else None
        found = self.found_supplements[key]
        if found is None:
            return None

        def visible(candidate):
            return self.can_view_supplement(candidate, collection_version)
        if visible(found) and applies_to(found, base):
            return found
        return None if pins_a_version(entry) else newest_applying(found, base, visible)

    def resolve_supplement(self, url, version=None, namespace=None):
        """The source version a supplement's canonical (or OCL path) and version name, as references resolve them, in
        `namespace`; one with no id when nothing's there. A subclass with content of its own looks there first"""
        from core.sources.models import Source
        from core.sources.supplements import stored_version
        return self.resolve(Source, url, namespace, stored_version(version))[0]

    @staticmethod
    def declaring_namespace(collection_version):
        """Where a collection version's declared supplements resolve: its owner's namespace while the URL registries
        are on, as its references' canonicals do (Expansion.get_system_version_namespace)"""
        return collection_version.parent_url if Toggle.get(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE) else None

    def default_supplements(self, base):  # pylint: disable=unused-argument
        """
        The supplement versions it applies to a code system version though nobody names or declares them: none here. A
        stored supplement isn't applied by default until OCL decides who sets a code system's default supplements
        (OpenConceptLab/ocl_issues#3033 D3, D4); a subclass with content of its own gives the global supplements it
        carries.
        """
        return []

    def can_view_supplement(self, version, collection_version=None):
        """Whether a supplement version may apply for whom it answers: at request time for its caller the caller; else
        the creator of the collection version that declares it, as for its references, and with none the caller"""
        if self.answers_caller or collection_version is None:
            return self.can_view(version)
        return version.can_view_all_content(collection_version.created_by)

    def require_applied(self, bases, collection_version=None, named=True):
        """
        Under FHIR's rules, SupplementNotFound for the first supplement named (unless `named` is False: for a value set
        the one answered for imports, whose own declarations alone are its), then declared by `collection_version`,
        that applies to none of these code system versions (those a request used): one that can't be found, one the
        caller can't see, and one pinned to other versions all read the same (D9). What answers a request asks it;
        building an expansion never does, so a stored build doesn't fail on it.
        """
        from core.sources.supplements import SupplementNotFound
        entries = [*(self.named_supplements if named else ()),
                   *(getattr(collection_version, 'declared_supplements', None) or ())]
        if not entries or not self.fhir_rules:
            return
        applied = set()
        for base in bases:
            self.supplements_for(base, collection_version)
            applied |= self.supplement_uses.get((base.id, getattr(collection_version, 'id', None)), ((), set()))[1]
        missing = next((entry for entry in entries if entry not in applied), None)
        if missing is not None:
            raise SupplementNotFound(missing)

    def merged(self, base, concepts, collection_version=None):
        """{concept id: MergedConcept} of a code system version's concepts with the supplements that apply to it
        (supplements_for; core.sources.supplements.merge)"""
        from core.sources.supplements import merge
        return merge(concepts, self.supplements_for(base, collection_version), base.case_sensitive is not False,
                     codes_as_written=self.codes_as_written(base), supplement_as_written=self.codes_as_written)

    def codes_as_written(self, version):  # pylint: disable=unused-argument
        """Whether a source version's codes are as written (merge): not OCL's stored content, which may hold a code
        percent-encoded; a subclass's own content may be"""
        return False

    @staticmethod
    def split_version(url, version=None):
        """
        A url|version as (url, version), a version given apart winning, as the resolver reads them. As written: what
        the resolver refuses (two |), and an OCL path with a ':' in its version, which the resolver reads as canonical.
        """
        head, separator, tail = (url or '').partition('|')
        if not separator or '|' in tail or (':' in tail and not is_canonical_uri(head)):
            return url, version
        return head, version or tail or None


class CodeReferenceBatch:
    """
    References to one concept by its code (CollectionReference.is_plain_code_reference), evaluated together: each
    source version they're evaluated in is searched once, for every code it was told of, and each reference finds what
    it would on its own (in a version, the concept with that code, the newest if the version holds more than one; in
    HEAD, the concept itself), in the versions its viewer (CollectionReference.viewer) can view.
    Expansion.add_references takes a run of them before any other reference and includes them as it would one at a
    time; later runs reuse what was found.
    """

    def __init__(self, references=(), evaluation=None):
        # the codes of every reference it may be given, decoded, by the repository its system names (repository_key)
        self.codes = {}
        for reference in references:
            self.codes.setdefault(self.repository_key(reference.system), set()).add(decode_string(reference.code))
        # the build's evaluation: under its rules (FHIR's) a code with no exact match is found ignoring case in a
        # source that isn't case-sensitive, so neither is asked about a code that has an exact match
        self.evaluation = evaluation
        self.references = []  # (reference, the source versions it's evaluated in), in order
        self.viewable = {}  # (version id, viewer key): whether the viewer can view all of the version
        self.searched = {}  # version id: the codes it was searched for exactly
        self.folded = {}  # version id: the codes with no exact match it was searched for ignoring case
        self.ignore_case = {}  # version id: whether its codes are matched ignoring case (ignores_case)
        self.found = {}  # (version id, code): the concept it finds

    @property
    def fhir_rules(self):
        return bool(self.evaluation and self.evaluation.fhir_rules)

    @staticmethod
    def repository_key(url):
        """The repository a reference's system, or a version's URL, names as written: with no version"""
        url, _ = ExpansionEvaluation.split_version(url)
        if not url or is_canonical_uri(url):
            return url
        return drop_version(url if url.endswith('/') else url + '/')

    def told_codes(self, version, systems):
        """The codes it was told of that may resolve to the version: of references naming its repository by its
        OCL path or canonical URL, or as `systems` do. Another source's are left out, and any its evaluation is
        narrowed away from (narrowed_out)"""
        keys = {self.repository_key(system) for system in systems}
        keys |= {self.repository_key(version.uri), version.canonical_url}
        return {code for code in set().union(*(self.codes.get(key, ()) for key in keys if key))
                if not self.narrowed_out(code)}

    def add(self, reference, system_versions):
        self.references.append((reference, system_versions))

    def take(self):
        """evaluate() for those added so far, which it then forgets"""
        results = self.evaluate() if self.references else []
        self.references = []
        return results

    def can_view(self, version, reference):
        key = (version.id, reference.evaluation.viewer_key(reference))
        if key not in self.viewable:
            self.viewable[key] = reference.evaluation.can_view(version, reference)
        return self.viewable[key]

    def narrowed_out(self, code):
        """Whether its evaluation is narrowed away from a code (decoded; ExpansionEvaluation.keeps_code): a reference to
        it then selects nothing, as one whose selection is narrowed would"""
        return self.evaluation is not None and not self.evaluation.keeps_code(code)

    def evaluate(self):
        """[(reference, its source versions its viewer can view, the ids of the concepts it finds)], in the order added:
        one with none it can view is evaluated in none, so isn't resolved"""
        needed = {}
        for reference, versions in self.references:
            for version in versions:
                if self.can_view(version, reference) and not self.narrowed_out(decode_string(reference.code)):
                    _, codes, systems = needed.setdefault(version.id, (version, set(), set()))
                    codes.add(decode_string(reference.code))
                    systems.add(reference.system)
        for version, codes, systems in needed.values():
            searched = self.searched.setdefault(version.id, set())
            if codes - searched:
                self.search(version, (codes | self.told_codes(version, systems)) - searched)
            folded = self.folded.setdefault(version.id, set())
            if any((version.id, code) not in self.found for code in codes - folded) and self.ignores_case(version):
                # every code it was searched for that has no exact match, at once
                self.search_folded(version, {
                    code for code in self.searched[version.id] - folded if (version.id, code) not in self.found})
        results = []
        for reference, versions in self.references:
            viewable = [version for version in versions if self.can_view(version, reference)]
            # a code narrowed away finds nothing, though a search under another narrowing found it
            results.append((reference, viewable, set() if self.narrowed_out(decode_string(reference.code)) else {
                self.found[key] for key in ((version.id, decode_string(reference.code)) for version in viewable)
                if key in self.found}))
        return results

    def ignores_case(self, version):
        """
        Whether a version's codes are matched ignoring case: under the evaluation's rules (read at most once a build),
        in a source that isn't case-sensitive (core.collections.filters.codes_ignore_case, asked once a version). Asked
        only for a code with no exact match, so a build whose codes all match reads neither, and a source is asked only
        under the rules.
        """
        if version.id not in self.ignore_case:
            from core.collections.filters import codes_ignore_case
            self.ignore_case[version.id] = self.fhir_rules and codes_ignore_case(version)
        return self.ignore_case[version.id]

    @staticmethod
    def concepts_of(version):
        concepts = version.concepts.all()
        return concepts.filter(id=F('versioned_object_id')) if version.is_head else concepts

    def found_by_version(self, reference, versions):
        """[(version, the id of the concept it finds there)] for a reference evaluate() took, in the versions it found
        one in"""
        code = decode_string(reference.code)
        return [
            (version, self.found[(version.id, code)]) for version in versions
            if (version.id, code) in self.found and self.viewable.get(
                (version.id, reference.evaluation.viewer_key(reference)))]

    def search(self, version, codes):
        """Each code's concept in the version, exactly: the newest, if it holds more than one"""
        for code, concept_id in self.concepts_of(version).filter(mnemonic__in=codes).values_list('mnemonic', 'id'):
            self.found[(version.id, code)] = max(concept_id, self.found.get((version.id, code), concept_id))
        self.searched[version.id] |= codes

    def search_folded(self, version, codes):
        """Codes with no exact match: the newest concept with the code itself, if one has come since, else the newest
        whose code differs only in case"""
        newest, newest_folded = {}, {}
        for code, concept_id in self.concepts_of(version).filter(
                In(Lower('mnemonic'), {code.lower() for code in codes})).values_list('mnemonic', 'id'):
            newest[code] = max(concept_id, newest.get(code, concept_id))
            newest_folded[code.lower()] = max(concept_id, newest_folded.get(code.lower(), concept_id))
        for code in codes:
            found = newest.get(code) or newest_folded.get(code.lower())
            if found:
                self.found[(version.id, code)] = found
        self.folded[version.id] |= codes


class EvaluationResolution(ReferenceResolution):
    """The default rules, with the version rules when its evaluation follows FHIR's: asked only when a version needs
    them, so an evaluation that meets no wildcard and no declared version algorithm never reads the toggle"""

    def __init__(self, evaluation):
        self.evaluation = evaluation

    @property
    def version_rules(self):
        return self.evaluation.fhir_rules
