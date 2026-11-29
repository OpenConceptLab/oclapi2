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
from core.common.utils import is_canonical_uri, decode_string
from core.side_effects import refusing_side_effects, refuse, DeadlineExceeded, current_deadline
from core.toggles.models import Toggle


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
# the share of a 32-bit id range at which request-time evaluations stop, leaving the rest to OCL's own writes
LINK_SEQUENCE_LIMIT = 0.9
INT32_MAX = 2 ** 31 - 1


def link_sequence_usage():
    """{link table: the share of its 32-bit id range its sequence has used}, for LINK_SEQUENCE_TABLES"""
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT tables.name, COALESCE(sequences.last_value, 0), LEAST(sequences.max_value, %s) '
            'FROM unnest(%s::text[]) AS tables(name) JOIN pg_sequences sequences '
            "ON sequences.schemaname || '.' || sequences.sequencename = pg_get_serial_sequence(tables.name, 'id')",
            [INT32_MAX, list(LINK_SEQUENCE_TABLES)])
        return {table: last_value / max_value for table, last_value, max_value in cursor.fetchall()}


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

    resolution: the ReferenceResolution stored repositories resolve under; None for the default rules.

    at_request_time() opens it for one request.
    """
    is_request_time = False
    deadline = None  # time.monotonic() by which a request-time evaluation ends

    def __init__(self, fhir_rules=None, resolution=None):
        self._fhir_rules = fhir_rules
        self.resolution = resolution

    @contextmanager
    def at_request_time(self, seconds):
        """
        Open for one request: in a transaction rolled back when it closes, so nothing it writes is kept, with side
        effects refused (core.side_effects: tasks, cache and search index writes, and on_commit hooks, which the
        rollback would drop anyway) and one deadline, `seconds` from now, for all of it. Each statement may take only
        the time left (SET LOCAL statement_timeout, which the rollback undoes), loops check it (check_deadline), and
        so does closing. Running out raises EvaluationTooCostly, once rolled back. Expansions evaluated under it are
        built at once, unindexed, with no write-back, health marks or tasks. It doesn't open (EvaluationUnavailable)
        once a link table's sequence reaches LINK_SEQUENCE_LIMIT.
        """
        outer = current_deadline()  # one this opens within: its own can't end later
        self.deadline = time.monotonic() + seconds if outer is None else min(time.monotonic() + seconds, outer)
        try:
            with transaction.atomic(), refusing_side_effects(lambda: self.deadline), \
                    connection.execute_wrapper(self.within_deadline), refusing_on_commit():
                near_limit = sorted(
                    table for table, used in link_sequence_usage().items() if used >= LINK_SEQUENCE_LIMIT)
                if near_limit:
                    raise EvaluationUnavailable(f"Link sequences near their 32-bit limit: {', '.join(near_limit)}")
                self.check_deadline()
                self.is_request_time = True
                try:
                    yield self
                    self.check_deadline()
                finally:
                    self.is_request_time = False
                    transaction.set_rollback(True)
        except OperationalError as ex:
            if getattr(ex.__cause__, 'pgcode', None) != errorcodes.QUERY_CANCELED:
                raise
            raise EvaluationTooCostly() from ex
        except (DeadlineExceeded, ConnectionTimeout) as ex:  # a search index read out of time
            raise EvaluationTooCostly() from ex
        finally:
            self.deadline = None

    def within_deadline(self, execute, sql, params, many, context):
        """An execute wrapper: the statement may take only the time left. Not a savepoint's rollback or release, nor
        a statement in a failed transaction, which takes nothing else until rolled back: they run as they are"""
        if (isinstance(sql, str) and sql.startswith(('ROLLBACK TO SAVEPOINT', 'RELEASE SAVEPOINT'))) or \
                context['connection'].connection.info.transaction_status == TRANSACTION_STATUS_INERROR:
            return execute(sql, params, many, context)
        left = math.ceil((self.deadline - time.monotonic()) * 1000)
        if left <= 0:
            raise EvaluationTooCostly()
        with context['connection'].connection.cursor() as cursor:  # the driver's own cursor, past the wrappers
            cursor.execute('SET LOCAL statement_timeout = %s', [left])
        return execute(sql, params, many, context)

    def check_deadline(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise EvaluationTooCostly()

    @cached_property
    def fhir_rules(self):
        if self._fhir_rules is None:
            return bool(Toggle.get(EXPANSION_FHIR_RULES_TOGGLE))
        return self._fhir_rules

    def resolve(self, klass, url, namespace=None, version=None):
        """
        (repo version, registry entry) for what a reference, a value set or a system-version entry names, with the
        version apart from the URL (split_version). A subclass with content of its own answers for it here, before
        the shared resolver, which with the URL registry on answers a canonical with no registry entry as unresolved
        without asking its resolution.
        """
        return klass.resolve_reference_expression(url, namespace, version, resolution=self.resolution)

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
    HEAD, the concept itself), in the versions its creator can view. Expansion.add_references takes a run of them
    before any other reference and includes them as it would one at a time; later runs reuse what was found.
    """

    def __init__(self, codes=(), evaluation=None):
        self.codes = set(codes)  # the codes of every reference it may be given, decoded
        # the build's evaluation: under its rules (FHIR's) a code with no exact match is found ignoring case in a
        # source that isn't case-sensitive, so neither is asked about a code that has an exact match
        self.evaluation = evaluation
        self.references = []  # (reference, the source versions it's evaluated in), in order
        self.viewable = {}  # (version id, creator id): whether the creator can view all of the version
        self.searched = {}  # version id: the codes it was searched for exactly
        self.folded = {}  # version id: the codes with no exact match it was searched for ignoring case
        self.ignore_case = {}  # version id: whether its codes are matched ignoring case (ignores_case)
        self.found = {}  # (version id, code): the concept it finds

    @property
    def fhir_rules(self):
        return bool(self.evaluation and self.evaluation.fhir_rules)

    def add(self, reference, system_versions):
        self.references.append((reference, system_versions))

    def take(self):
        """evaluate() for those added so far, which it then forgets"""
        results = self.evaluate() if self.references else []
        self.references = []
        return results

    def can_view(self, version, reference):
        key = (version.id, reference.created_by_id)
        if key not in self.viewable:
            self.viewable[key] = version.can_view_all_content(reference.created_by)
        return self.viewable[key]

    def evaluate(self):
        """[(reference, its source versions, the ids of the concepts it finds)], in the order added"""
        needed = {}
        for reference, versions in self.references:
            for version in versions:
                if self.can_view(version, reference):
                    needed.setdefault(version.id, (version, set()))[1].add(decode_string(reference.code))
        for version, codes in needed.values():
            searched = self.searched.setdefault(version.id, set())
            if codes - searched:
                self.search(version, (codes | self.codes) - searched)
            folded = self.folded.setdefault(version.id, set())
            if any((version.id, code) not in self.found for code in codes - folded) and self.ignores_case(version):
                # every code it was searched for that has no exact match, at once
                self.search_folded(version, {
                    code for code in self.searched[version.id] - folded if (version.id, code) not in self.found})
        return [
            (reference, versions, {
                self.found[key] for key in ((version.id, decode_string(reference.code)) for version in versions)
                if key in self.found and self.viewable[(key[0], reference.created_by_id)]})
            for reference, versions in self.references]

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
