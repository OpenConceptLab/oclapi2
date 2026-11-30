import math
import time
from contextlib import contextmanager

from django.db import connection, connections, transaction, OperationalError, DEFAULT_DB_ALIAS
from django.db.models import F
from django.utils.functional import cached_property
from elastic_transport import ConnectionTimeout
from psycopg2 import errorcodes
from psycopg2.extensions import TRANSACTION_STATUS_INERROR

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.common.models import ReferenceResolution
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

    resolution: the ReferenceResolution stored repositories resolve under; None for the default rules, which follow
    the version rules (wildcards, a declared version algorithm) when fhir_rules does. A resolution given decides its
    own version rules.

    at_request_time() opens it for one request.
    """
    is_request_time = False
    deadline = None  # time.monotonic() by which a request-time evaluation ends
    # the collection versions being evaluated under it, outermost first, as one's imports are (core.collections.imports)
    import_chain = ()

    def __init__(self, fhir_rules=None, resolution=None):
        self._fhir_rules = fhir_rules
        self.resolution = resolution
        self.built = {}  # expansion id: the version parameters it was built under at request time under this
        self.imports = {}  # (collection version id, parameters): an import evaluated at request time under this

    def has_own(self, klass, url):  # pylint: disable=unused-argument
        """
        Whether it resolves `url`, for a repository of `klass`, to content of its own ahead of OCL's stored content:
        none here; a subclass's own (a canonical a request carries). A stored expansion that used a repository at that
        URL, or couldn't resolve it, is evaluated again rather than read when imported (core.collections.imports).
        """
        return False

    def default_expansion(self, version):
        """
        The default expansion an import of a value set version reads (core.collections.imports), or None: its stored
        one here; a subclass's own for a version of content of its own it builds while evaluating an import that
        reaches it.
        """
        return version.expansion if version.expansion_uri else None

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
    def at_request_time(self, seconds=None):
        """
        Open for one request: in a transaction rolled back when it closes, so nothing it writes is kept, with side
        effects refused (core.side_effects: tasks, cache and search index writes, and on_commit hooks, which the
        rollback would drop anyway) and one deadline, `seconds` from now, for all of it. Each statement may take only
        the time left (SET LOCAL statement_timeout, which the rollback undoes), loops check it (check_deadline), and
        so does closing. Running out raises EvaluationTooCostly, once rolled back. Expansions evaluated under it are
        built at once, unindexed, with no write-back, health marks or tasks. It doesn't open (EvaluationUnavailable)
        once a link table's sequence reaches LINK_SEQUENCE_LIMIT. With no `seconds` it has no deadline of its own, as
        when an expansion built outside a request evaluates an import (core.collections.imports): one it opens within
        still applies.
        """
        outer = current_deadline()  # one this opens within: its own can't end later
        built, imports = dict(self.built), dict(self.imports)  # what it builds while open is gone once it closes
        if seconds is None:
            self.deadline = outer
        else:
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
            self.built, self.imports = built, imports

    def within_deadline(self, execute, sql, params, many, context):
        """An execute wrapper: the statement may take only the time left. With no deadline, nor a savepoint's
        rollback or release, nor a statement in a failed transaction, which takes nothing else until rolled back: they
        run as they are"""
        if self.deadline is None or (
                isinstance(sql, str) and sql.startswith(('ROLLBACK TO SAVEPOINT', 'RELEASE SAVEPOINT'))) or \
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

    @property
    def knows_fhir_rules(self):
        """Whether asking fhir_rules reads nothing: its caller gave it, or it was read already"""
        return self._fhir_rules is not None or 'fhir_rules' in self.__dict__

    def resolve(self, klass, url, namespace=None, version=None):
        """
        (repo version, registry entry) for what a reference, a value set or a system-version entry names, with the
        version apart from the URL (split_version). A subclass with content of its own answers for it here, before
        the shared resolver, which with the URL registry on answers a canonical with no registry entry as unresolved
        without asking its resolution.
        """
        return klass.resolve_reference_expression(
            url, namespace, version, resolution=self.resolution or EvaluationResolution(self))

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

    def __init__(self, codes=()):
        self.codes = set(codes)  # the codes of every reference it may be given, decoded
        self.references = []  # (reference, the source versions it's evaluated in), in order
        self.viewable = {}  # (version id, creator id): whether the creator can view all of the version
        self.searched = {}  # version id: the codes it was searched for
        self.found = {}  # (version id, code): the concept it finds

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
        return [
            (reference, versions, {
                self.found[key] for key in ((version.id, decode_string(reference.code)) for version in versions)
                if key in self.found and self.viewable[(key[0], reference.created_by_id)]})
            for reference, versions in self.references]

    def found_by_version(self, reference, versions):
        """[(version, the id of the concept it finds there)] for a reference evaluate() took, in the versions it found
        one in"""
        code = decode_string(reference.code)
        return [
            (version, self.found[(version.id, code)]) for version in versions
            if (version.id, code) in self.found and self.viewable.get((version.id, reference.created_by_id))]

    def search(self, version, codes):
        concepts = version.concepts.filter(mnemonic__in=codes)
        if version.is_head:
            concepts = concepts.filter(id=F('versioned_object_id'))
        for code, concept_id in concepts.values_list('mnemonic', 'id'):
            self.found[(version.id, code)] = max(concept_id, self.found.get((version.id, code), concept_id))
        self.searched[version.id] |= codes


class EvaluationResolution(ReferenceResolution):
    """The default rules, with the version rules when its evaluation follows FHIR's: asked only when a version needs
    them, so an evaluation that meets no wildcard and no declared version algorithm never reads the toggle"""

    def __init__(self, evaluation):
        self.evaluation = evaluation

    @property
    def version_rules(self):
        return self.evaluation.fhir_rules
