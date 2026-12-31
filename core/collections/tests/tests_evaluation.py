import json
import time
from contextlib import nullcontext
from io import StringIO

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connection, transaction, IntegrityError
from django.db.models import F
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from elastic_transport import Transport, ConnectionTimeout
from elasticsearch_dsl.connections import connections as connections_es
from mock import patch, PropertyMock, Mock
from psycopg2 import sql as psycopg2_sql

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE, REFERENCE_FOUND_NOTHING, \
    REFERENCE_EXCLUDED_BY_PARAMETERS, RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE
from core.collections.evaluation import ExpansionEvaluation, EvaluationTooCostly, EvaluationUnavailable, \
    LINK_SEQUENCE_TABLES, link_sequence_usage, STATEMENT_TIMEOUT_MARGIN, CodeReferenceBatch
from core.collections.models import CollectionReference, Expansion, Collection, ExpansionTextFilterParameter
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory, UserCollectionFactory
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW
from core.common.tasks import delete_s3_objects, seed_children_to_new_version
from core.common.tests import OCLTestCase, OCLAPITestCase
from core.common.tests_side_effects import REFUSING_LOCMEM
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.orgs.constants import ORG_OBJECT_TYPE
from core.orgs.tests.factories import OrganizationFactory
from core.side_effects import SideEffectRefused, current_deadline
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.users.constants import USER_OBJECT_TYPE
from core.users.tests.factories import UserProfileFactory

CANONICAL = 'http://example.org/cs/acme'


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


class AnswersFirst(ExpansionEvaluation):
    """An evaluation with its own content: one canonical answers with the version given, before the shared resolver"""

    def __init__(self, url, answer, **kwargs):
        super().__init__(**kwargs)
        self.url, self.answer, self.calls = url, answer, []

    def resolve(self, klass, url, namespace=None, version=None):
        self.calls.append((klass.__name__, url, version))
        if url == self.url:
            return self.answer, None
        return super().resolve(klass, url, namespace, version)


class ExpansionEvaluationTest(OCLTestCase):
    def test_rules_follow_the_toggle_unless_the_evaluation_sets_them(self):
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.assertFalse(ExpansionEvaluation().fhir_rules)
        self.assertTrue(ExpansionEvaluation(fhir_rules=True).fhir_rules)

        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertTrue(ExpansionEvaluation().fhir_rules)
        self.assertFalse(ExpansionEvaluation(fhir_rules=False).fhir_rules)

    def test_the_toggle_is_read_only_when_the_rules_are_asked(self):
        with patch.object(Toggle, 'get') as toggle_get:
            evaluation = ExpansionEvaluation()
            toggle_get.assert_not_called()
            toggle_get.return_value = True
            self.assertTrue(evaluation.fhir_rules)
            self.assertTrue(evaluation.fhir_rules)
        toggle_get.assert_called_once_with(EXPANSION_FHIR_RULES_TOGGLE)

    def test_the_toggle_ships_off_in_every_environment(self):
        toggle = Toggle.objects.get(name=EXPANSION_FHIR_RULES_TOGGLE)  # as core/fixtures/toggles.json has it
        self.assertTrue(toggle.is_active)
        self.assertEqual([
            env for env in ('dev', 'qa', 'demo', 'staging', 'who_staging', 'production') if getattr(toggle, env)], [])
        self.assertFalse(ExpansionEvaluation().fhir_rules)

    def test_a_dry_run_can_turn_the_toggle_on(self):
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        out = StringIO()
        call_command('dry_run_expansions', expansion.uri, '--toggle', EXPANSION_FHIR_RULES_TOGGLE, stdout=out)
        self.assertIn(f'{expansion.uri} (', out.getvalue())  # its report; a failure reads "<uri>: failed"

    def test_split_version(self):
        split = ExpansionEvaluation.split_version
        self.assertEqual(split('http://a.org/cs|1.0'), ('http://a.org/cs', '1.0'))
        self.assertEqual(split('http://a.org/cs|1.0', '2.0'), ('http://a.org/cs', '2.0'))
        self.assertEqual(split('http://a.org/cs', '2.0'), ('http://a.org/cs', '2.0'))
        self.assertEqual(split('http://a.org/cs|'), ('http://a.org/cs', None))
        self.assertEqual(split('/orgs/O/collections/V/|v1'), ('/orgs/O/collections/V/', 'v1'))
        # as written: a path whose version is in the path, one the resolver reads as canonical for the ':' in its
        # version, and what the resolver refuses
        self.assertEqual(split('/orgs/O/sources/S/v1/'), ('/orgs/O/sources/S/v1/', None))
        self.assertEqual(split('/orgs/O/sources/S/|1:2'), ('/orgs/O/sources/S/|1:2', None))
        self.assertEqual(split('http://a.org/cs|1|2'), ('http://a.org/cs|1|2', None))
        self.assertEqual(split(None), (None, None))

    def test_default_resolve_is_the_shared_resolver(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        source = OrganizationSourceFactory(canonical_url=CANONICAL)
        v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True,
            canonical_url=CANONICAL)

        version, _ = ExpansionEvaluation().resolve(Source, CANONICAL)

        self.assertEqual(version, v1)
        self.assertEqual(version, Source.resolve_reference_expression(CANONICAL)[0])
        self.assertEqual(ExpansionEvaluation().resolve(Source, CANONICAL, version='v1')[0], v1)


class ExpansionEvaluationResolutionTest(OCLTestCase):
    """What references and version parameters name resolves through the evaluation an expansion is given"""

    def setUp(self):
        super().setUp()
        # two stored copies of one canonical: the shared resolver picks the lower id, or none with the registry on
        self.stored = OrganizationSourceFactory(canonical_url=CANONICAL)
        ConceptFactory(parent=self.stored, mnemonic='c1')
        self.other = OrganizationSourceFactory(canonical_url=CANONICAL)
        self.other_concept = ConceptFactory(parent=self.other, mnemonic='c1')
        self.collection = OrganizationCollectionFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')

    def add_reference(self, **kwargs):
        reference = CollectionReference(collection=self.collection, expression=CANONICAL, **kwargs)
        reference.save()
        return reference

    def rebuild(self, evaluation=None):
        self.expansion.add_references(
            self.collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=evaluation)
        return set(self.expansion.concepts.values_list('id', flat=True))

    def test_reference_resolves_through_the_evaluation_before_the_registry(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        self.add_reference(system=CANONICAL, code='c1')

        self.assertEqual(self.rebuild(), set())  # no registry entry: unresolved
        evaluation = AnswersFirst(CANONICAL, self.other)
        self.assertEqual(self.rebuild(evaluation), {self.other_concept.id})
        self.assertIn(('Source', CANONICAL, None), evaluation.calls)

    def test_evaluation_gets_the_version_apart_from_the_url(self):
        self.add_reference(system=f'{CANONICAL}|v1', code='c1')
        self.add_reference(system=CANONICAL, version='v2', code='c1')
        evaluation = AnswersFirst('none', None)

        self.rebuild(evaluation)

        self.assertIn(('Source', CANONICAL, 'v1'), evaluation.calls)
        self.assertIn(('Source', CANONICAL, 'v2'), evaluation.calls)

    def test_system_version_entries_resolve_through_the_evaluation(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        self.expansion.parameters = {'system-version': f'{CANONICAL}|HEAD'}
        self.expansion.save()
        self.add_reference(system=CANONICAL, code='c1')
        evaluation = AnswersFirst(CANONICAL, self.other)

        self.assertEqual(self.rebuild(evaluation), {self.other_concept.id})
        self.assertIn(('Source', CANONICAL, 'HEAD'), evaluation.calls)
        self.assertEqual(self.expansion.unresolved_repo_versions, [])

    def test_value_set_references_resolve_through_the_evaluation(self):
        valueset_url = 'http://example.org/vs/acme'
        valueset = OrganizationCollectionFactory(canonical_url=valueset_url)
        valueset_expansion = ExpansionFactory(collection_version=valueset, mnemonic='e1')
        valueset.expansion_uri = valueset_expansion.uri
        valueset.save()
        valueset_expansion.concepts.add(self.other_concept)
        self.add_reference(system=self.other.uri, valueset=[f'{valueset_url}|v9'])
        evaluation = AnswersFirst(valueset_url, valueset)

        self.assertEqual(self.rebuild(evaluation), {self.other_concept.id})
        self.assertIn(('Collection', valueset_url, 'v9'), evaluation.calls)

    def test_references_resolve_as_before_once_the_evaluation_ends(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        reference = self.add_reference(system=CANONICAL, code='c1')

        self.expansion.add_references(
            [reference], index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=AnswersFirst(CANONICAL, self.other))

        self.assertIsNone(reference.resolve_expression_system_version)
        self.assertEqual(type(reference.evaluation), ExpansionEvaluation)

    def test_an_expansion_without_an_evaluation_leaves_its_references_evaluation_alone(self):
        reference = self.add_reference(system=self.other.uri, code='c1')
        own = reference.evaluation

        with patch.object(CollectionReference, 'set_evaluation') as set_evaluation:
            self.expansion.add_references([reference], index=False, is_adding_all=True, force_reevaluate=True)

        set_evaluation.assert_not_called()
        self.assertIs(reference.evaluation, own)


def row_counts():
    with connection.cursor() as cursor:
        counts = {}
        for table in connection.introspection.table_names(cursor):
            cursor.execute(f'SELECT count(*) FROM "{table}"')
            counts[table] = cursor.fetchone()[0]
    return counts


class RequestTimeEvaluationTest(OCLTestCase):
    """An evaluation opened for one request: built now, rolled back, with side effects refused, within a deadline"""

    def setUp(self):
        super().setUp()
        with connection.cursor() as cursor:  # a known timeout in effect: none, whatever the server's own default
            cursor.execute('SET LOCAL statement_timeout = 0')
        self.source = OrganizationSourceFactory()
        self.c1 = ConceptFactory(parent=self.source, mnemonic='c1')
        self.c2 = ConceptFactory(parent=self.source, mnemonic='c2')
        self.c3 = ConceptFactory(parent=self.source, mnemonic='c3')
        MappingFactory(parent=self.source, from_concept=self.c1, to_concept=self.c3)
        self.collection = OrganizationCollectionFactory()
        for kwargs in (
                {'code': 'c1', 'cascade': 'sourcetoconcepts'}, {'code': 'c2'}, {'code': 'missing'},
                {'code': 'c2', 'include': False}):
            CollectionReference(
                collection=self.collection, system=self.source.uri, expression=self.source.uri, **kwargs).save()
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.expansion.seed_children(index=False)
        self.members = set(self.expansion.concepts.values_list('id', flat=True))
        self.assertEqual(
            set(self.expansion.concepts.values_list('mnemonic', flat=True)), {'c1', 'c3'})

    def test_builds_an_expansion_now_and_keeps_nothing(self):
        before = row_counts()
        with override_settings(CACHES=REFUSING_LOCMEM), \
                ExpansionEvaluation(fhir_rules=True).at_request_time(seconds=30) as evaluation:
            expansion = Expansion.build_at_request_time(self.collection, evaluation)
            self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), self.members)
            self.assertEqual(expansion.concepts.filter(mnemonic='c2').count(), 0)
            self.assertFalse(expansion.is_processing)
        self.assertEqual(row_counts(), before)
        self.assertFalse(Expansion.objects.filter(id=expansion.id).exists())

    def test_build_at_request_time_needs_an_open_evaluation(self):
        with self.assertRaises(ValueError):
            Expansion.build_at_request_time(self.collection, ExpansionEvaluation())

    def test_a_stored_expansion_is_not_evaluated_at_request_time(self):
        """Its rows would be locked, and its members cleared, until the rollback: refused before anything is written"""
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation:
            expansion = Expansion.objects.get(id=self.expansion.id)
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaisesMessage(ValueError, 'build_at_request_time'):
                    expansion.seed_children(index=True, force_reevaluate=True, evaluation=evaluation)
                with self.assertRaisesMessage(ValueError, 'build_at_request_time'):
                    expansion.add_references(
                        list(self.collection.references.all()), is_adding_all=True, force_reevaluate=True,
                        evaluation=evaluation)
            self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), self.members)
        self.assertEqual(
            [query['sql'] for query in queries.captured_queries
             if query['sql'].startswith(('INSERT', 'UPDATE', 'DELETE')) or 'FOR UPDATE' in query['sql']], [])
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation:  # its own, built under it
            self.assertEqual(
                set(Expansion.build_at_request_time(self.collection, evaluation).concepts.values_list(
                    'id', flat=True)), self.members)

    def test_side_effects_are_refused_only_while_it_is_open(self):
        with override_settings(CACHES=REFUSING_LOCMEM):
            with ExpansionEvaluation().at_request_time(seconds=30):
                with self.assertRaises(SideEffectRefused):
                    cache.set('request-time', 1)
                with self.assertRaises(SideEffectRefused):
                    delete_s3_objects.apply_async(('a/',), queue='default')
            cache.set('request-time', 1)
            self.assertEqual(cache.get('request-time'), 1)
            cache.clear()

    def test_an_on_commit_hook_is_refused_when_registered(self):
        pending = len(connection.run_on_commit)
        with ExpansionEvaluation().at_request_time(seconds=30):
            with self.assertRaises(SideEffectRefused), transaction.atomic():
                transaction.on_commit(lambda: None)  # in a savepoint its block rolls back
            Expansion.objects.count()  # still open
        self.assertEqual(len(connection.run_on_commit), pending)
        transaction.on_commit(lambda: None)  # allowed again
        self.assertEqual(len(connection.run_on_commit), pending + 1)

    @override_settings(TEST_MODE=False)
    def test_an_on_commit_hook_is_dropped_in_production(self):
        pending = len(connection.run_on_commit)
        with self.assertLogs('core.side_effects', 'ERROR'), ExpansionEvaluation().at_request_time(seconds=30):
            transaction.on_commit(lambda: None)
        self.assertEqual(len(connection.run_on_commit), pending)

    def test_finishing_past_the_deadline_is_too_costly(self):
        with self.assertRaises(EvaluationTooCostly), ExpansionEvaluation().at_request_time(seconds=0.05):
            time.sleep(0.1)

    def test_the_deadline_covers_the_sequence_check(self):
        def slow_usage():
            time.sleep(0.1)
            return {}

        with patch('core.collections.evaluation.link_sequence_usage', side_effect=slow_usage), \
                self.assertRaises(EvaluationTooCostly):
            with ExpansionEvaluation().at_request_time(seconds=0.05):
                raise AssertionError('never opened')

    def test_members_removed_at_request_time_leave_the_stored_collection_alone(self):
        before = Collection.objects.filter(id=self.collection.id).values_list('last_child_removal_at', flat=True)[0]
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation, \
                CaptureQueriesContext(connection) as queries:
            expansion = Expansion.build_at_request_time(self.collection, evaluation)
            self.assertEqual(
                Collection.objects.filter(id=self.collection.id).values_list('last_child_removal_at', flat=True)[0],
                before)
        self.assertEqual(expansion.concepts.filter(mnemonic='c2').count(), 0)
        self.assertEqual(
            [query['sql'] for query in queries.captured_queries if query['sql'].startswith('UPDATE "collections"')],
            [])

    def test_the_sequence_check_runs_within_the_deadline(self):
        def blocked_usage():
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_sleep(3)')
            return {}

        with patch('core.collections.evaluation.link_sequence_usage', side_effect=blocked_usage), \
                self.assertRaises(EvaluationTooCostly):
            with ExpansionEvaluation().at_request_time(seconds=0.3):
                raise AssertionError('never opened')

    def test_a_nested_evaluation_ends_by_the_outer_ones_deadline(self):
        with self.assertRaises(EvaluationTooCostly), ExpansionEvaluation().at_request_time(seconds=0.3) as outer:
            with ExpansionEvaluation().at_request_time(seconds=30) as inner:
                self.assertLessEqual(inner.deadline, outer.deadline)
                self.assertEqual(current_deadline(), inner.deadline)
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_sleep(3)')

    def test_a_composed_query_runs_within_the_deadline(self):
        with ExpansionEvaluation().at_request_time(seconds=30), connection.cursor() as cursor:
            cursor.execute(psycopg2_sql.SQL('SELECT 1'))
            self.assertEqual(cursor.fetchone(), (1,))

    def test_an_error_caught_in_a_savepoint_leaves_the_evaluation_usable(self):
        name = Toggle.objects.values_list('name', flat=True).first()
        with ExpansionEvaluation().at_request_time(seconds=30):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Toggle.objects.create(name=name)
            self.assertTrue(Expansion.objects.filter(id=self.expansion.id).exists())

    def test_a_nested_evaluation_leaves_the_outer_one_refusing(self):
        pending = len(connection.run_on_commit)
        with ExpansionEvaluation().at_request_time(seconds=30):
            with ExpansionEvaluation().at_request_time(seconds=30):
                pass
            with self.assertRaises(SideEffectRefused):
                transaction.on_commit(lambda: None)
        transaction.on_commit(lambda: None)
        self.assertEqual(len(connection.run_on_commit), pending + 1)

    def test_a_search_index_read_out_of_time_is_too_costly(self):
        with patch.object(Transport, 'perform_request', side_effect=ConnectionTimeout('timed out')), \
                self.assertRaises(EvaluationTooCostly):
            with ExpansionEvaluation().at_request_time(seconds=30):
                connections_es.get_connection().search(index='concepts', body={})

    def test_each_statement_gets_the_time_left(self):
        outside = statement_timeout()
        with ExpansionEvaluation().at_request_time(seconds=30):
            first = statement_timeout()
            time.sleep(STATEMENT_TIMEOUT_MARGIN + 0.05)
            second = statement_timeout()
        self.assertTrue(first.endswith('ms') or first.endswith('s'), first)
        self.assertLessEqual(to_ms(first), 30000)
        self.assertLess(to_ms(second), to_ms(first))
        self.assertEqual(statement_timeout(), outside)

    def test_the_timeout_is_set_again_only_once_the_time_left_drops_by_the_margin(self):
        counted = Mock(wraps=ExpansionEvaluation.set_statement_timeout)
        with patch.object(ExpansionEvaluation, 'set_statement_timeout', staticmethod(counted)), \
                ExpansionEvaluation().at_request_time(seconds=30) as evaluation:
            self.assertEqual(counted.call_count, 1)  # by the sequence check's statement
            for _ in range(5):
                Expansion.objects.count()
            self.assertEqual(counted.call_count, 1)
            evaluation.deadline -= STATEMENT_TIMEOUT_MARGIN * 2  # as if that much time had passed
            Expansion.objects.count()
            self.assertEqual(counted.call_count, 2)
            with ExpansionEvaluation().at_request_time(seconds=1):  # a shorter one within it sets its own
                Expansion.objects.count()
                self.assertLessEqual(to_ms(statement_timeout()), 1000)
            self.assertGreater(to_ms(statement_timeout()), 1000)  # the outer one's again

    def test_a_wrapper_outside_it_that_sets_its_own_timeout_doesn_t_outlast_it(self):
        def long_timeout(execute, sql, params, many, context):  # as FHIR's search timeout does, before each statement
            with context['connection'].connection.cursor() as cursor:
                cursor.execute('SET LOCAL statement_timeout = 60000')
            return execute(sql, params, many, context)

        with connection.execute_wrapper(long_timeout), ExpansionEvaluation().at_request_time(seconds=1):
            Expansion.objects.count()
            self.assertLessEqual(to_ms(statement_timeout()), 1000)

    def test_a_shorter_timeout_in_effect_when_it_opens_is_kept(self):
        with connection.cursor() as cursor:  # as a server or role default would be
            cursor.execute('SET LOCAL statement_timeout = 5000')
        with ExpansionEvaluation().at_request_time(seconds=30):
            self.assertEqual(to_ms(statement_timeout()), 5000)

    def test_a_shorter_timeout_set_around_it_is_kept(self):
        def short_timeout(execute, sql, params, many, context):  # an enclosing search with 200 ms left
            with context['connection'].connection.cursor() as cursor:
                cursor.execute('SET LOCAL statement_timeout = 200')
            return execute(sql, params, many, context)

        with connection.execute_wrapper(short_timeout), ExpansionEvaluation().at_request_time(seconds=30):
            Expansion.objects.count()
            self.assertEqual(to_ms(statement_timeout()), 200)

    def test_a_savepoint_rollback_has_the_timeout_set_again(self):
        """Rolling back a savepoint undoes a SET LOCAL made in it: the next statement doesn't rely on it"""
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation:
            with transaction.atomic():
                evaluation.deadline -= 10  # set again in the savepoint: about 20 s
                Expansion.objects.count()
                transaction.set_rollback(True)  # back to about 30 s
            self.assertLessEqual(to_ms(statement_timeout()), 20000)

    def test_a_statement_past_the_deadline_is_cancelled_as_too_costly(self):
        with self.assertRaises(EvaluationTooCostly), ExpansionEvaluation().at_request_time(seconds=0.3):
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_sleep(3)')
        self.assertTrue(Expansion.objects.filter(id=self.expansion.id).exists())  # the connection works on

    def test_no_time_left_is_too_costly_before_a_statement_runs(self):
        with self.assertRaises(EvaluationTooCostly), ExpansionEvaluation().at_request_time(seconds=30) as evaluation:
            evaluation.deadline = time.monotonic()
            Expansion.objects.count()

    def test_with_no_deadline_a_statement_runs_as_it_is(self):
        """An evaluation with no deadline (one opened within none, with no time of its own) sets no timeout and
        cancels nothing"""
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation:
            in_effect = statement_timeout()
            evaluation.deadline = None
            Expansion.objects.count()
            self.assertEqual(statement_timeout(), in_effect)

    def test_add_references_checks_the_deadline_per_reference(self):
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation:
            with patch.object(evaluation, 'check_deadline', side_effect=EvaluationTooCostly) as check, \
                    self.assertRaises(EvaluationTooCostly):
                Expansion.build_at_request_time(self.collection, evaluation)
        check.assert_called_once_with()

    def test_check_deadline(self):
        evaluation = ExpansionEvaluation()
        evaluation.check_deadline()  # none set
        with evaluation.at_request_time(seconds=30):
            evaluation.check_deadline()
            evaluation.deadline = time.monotonic() - 1
            with self.assertRaises(EvaluationTooCostly):
                evaluation.check_deadline()
            evaluation.deadline = time.monotonic() + 30
        self.assertIsNone(evaluation.deadline)
        self.assertFalse(evaluation.is_request_time)


def to_ms(value):
    return float(value[:-2]) if value.endswith('ms') else float(value[:-1]) * 1000


def statement_timeout():
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('statement_timeout')")
        return cursor.fetchone()[0]


class RequestTimeVisibilityTest(OCLTestCase):
    """At request time, what references resolve to and find is what the caller can view, not what their creator can"""

    def setUp(self):
        super().setUp()
        self.private = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        self.member = UserProfileFactory()
        self.private.organization.members.add(self.member)
        concept = ConceptFactory(parent=self.private, mnemonic='p')
        self.v1 = OrganizationSourceFactory(
            mnemonic=self.private.mnemonic, organization=self.private.organization, version='v1',
            public_access=ACCESS_TYPE_NONE)
        self.v1_row = concept.get_latest_version()
        self.v1_row.sources.add(self.v1)
        # public, in the private source's organization, its references with no creator
        self.collection = OrganizationCollectionFactory(organization=self.private.organization)
        for kwargs in ({'code': 'p'}, {'code': 'p', 'cascade': 'sourcetoconcepts'}):
            CollectionReference(
                collection=self.collection, system=self.private.uri, expression=self.private.uri, **kwargs).save()

    def build(self, caller=None, parameters=None):
        """(members, the ids of the versions it recorded) of a request-time build for the caller"""
        with ExpansionEvaluation(caller=caller).at_request_time(seconds=30) as evaluation:
            expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            return set(expansion.concepts.values_list('id', flat=True)), {
                version.id for relation in Expansion.REPO_VERSION_RELATIONS
                for version in getattr(expansion, relation).all()}

    def test_a_private_version_in_system_version_reaches_only_a_caller_who_can_view_it(self):
        parameters = {'system-version': self.v1.uri}
        for caller in (None, AnonymousUser(), UserProfileFactory()):
            members, versions = self.build(caller, parameters)
            self.assertEqual(members, set(), caller)
            self.assertEqual(versions & {self.private.id, self.v1.id}, set(), caller)
        self.assertEqual(self.build(self.member, parameters)[0], {self.v1_row.id})

    def test_a_private_head_reaches_only_a_caller_who_can_view_it(self):
        self.assertEqual(self.build()[0], set())
        self.assertNotEqual(self.build(self.member)[0], set())

    def test_a_stored_build_still_reads_as_the_collection_s_owner(self):
        expansion = ExpansionFactory(collection_version=self.collection, parameters={'system-version': self.v1.uri})
        expansion.seed_children(index=False)
        self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), {self.v1_row.id})

    def test_a_newer_private_release_leaves_a_public_one_in_system_version_to_apply(self):
        """A public source whose latest release is private: the reference names the source, system-version its
        public release, which applies as it would for the creator. Without it, the private release answers as one
        not found"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='q')
        public_v1, private_v2 = (
            OrganizationSourceFactory(
                mnemonic=source.mnemonic, organization=source.organization, version=version, released=True,
                public_access=access)
            for version, access in (('v1', ACCESS_TYPE_VIEW), ('v2', ACCESS_TYPE_NONE)))
        row = concept.get_latest_version()
        row.sources.add(public_v1, private_v2)
        self.collection.references.all().delete()
        CollectionReference(
            collection=self.collection, system=source.uri, expression=source.uri, code='q',
            created_by=self.member).save()

        members, versions = self.build(parameters={'system-version': public_v1.uri})
        self.assertEqual(members, {row.id})
        self.assertNotIn(private_v2.id, versions)
        members, versions = self.build()
        self.assertEqual((members, versions & {private_v2.id}), (set(), set()))

    def test_opened_for_no_caller_it_views_as_the_collection_s_owner(self):
        """Opened only so that nothing is kept (for_caller False), as an expansion built outside a request may: each
        reference finds what its collection's owner can view, whoever created it, nothing is hidden, and a collection
        no caller could view is built"""
        parameters = {'system-version': self.v1.uri}
        private_collection = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        other_row = ConceptFactory(parent=self.private, mnemonic='q').get_latest_version()
        other_row.sources.add(self.v1)
        CollectionReference(  # by someone who can't view the private source: the owner is asked, not them
            collection=self.collection, system=self.private.uri, expression=self.private.uri, code='q',
            created_by=UserProfileFactory()).save()
        with ExpansionEvaluation().at_request_time(seconds=30, for_caller=False) as evaluation:
            expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), {self.v1_row.id, other_row.id})
            self.assertIn(self.v1, expansion.explicit_source_versions.all() | expansion.evaluated_source_versions.all())
            Expansion.build_at_request_time(private_collection, evaluation)
        self.assertFalse(evaluation.answers_caller)
        self.assertEqual(self.build(parameters=parameters)[0], set())  # for a caller, as before

    def test_a_collection_the_caller_can_t_view_isn_t_built(self):
        private_collection = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation, self.assertRaises(PermissionDenied):
            Expansion.build_at_request_time(private_collection, evaluation)

    def test_a_legacy_collection_with_two_owners_is_built_only_as_its_api_views_allow(self):
        """An old private row with both an organization and a user: its user, outside the organization, can't view it
        through the API, so it isn't built for them either"""
        user = UserProfileFactory()
        legacy = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        Collection.objects.filter(id=legacy.id).update(user=user)
        legacy.refresh_from_db()
        self.assertFalse(legacy.has_view_access(user))
        self.assertTrue(legacy.can_view_all_content(user))
        with ExpansionEvaluation(caller=user).at_request_time(seconds=30) as evaluation, \
                self.assertRaises(PermissionDenied):
            Expansion.build_at_request_time(legacy, evaluation)

    def test_what_the_caller_may_view_is_read_again_each_time_it_opens(self):
        """Access can change between two requests an evaluation answers"""
        evaluation = ExpansionEvaluation(caller=self.member)
        self.assertNotEqual(self.build_with(evaluation), set())
        self.private.organization.members.remove(self.member)
        self.assertEqual(self.build_with(evaluation), set())

    def build_with(self, evaluation):
        with evaluation.at_request_time(seconds=30):
            return set(Expansion.build_at_request_time(self.collection, evaluation).concepts.values_list(
                'id', flat=True))

    def test_an_evaluation_with_content_of_its_own_lets_its_own_versions_through(self):
        """Content an evaluation loads for its request, in an organization the caller can't view, reaches the caller
        when the evaluation says it may (can_view): its value sets are built, and their references find its concepts"""
        owner = self.private.organization

        class OwnContent(ExpansionEvaluation):
            def can_view(self, version, reference=None):
                return version.organization_id == owner.id or super().can_view(version, reference)

            def can_build(self, collection_version):
                return collection_version.organization_id == owner.id or super().can_build(collection_version)

        own_collection = OrganizationCollectionFactory(organization=owner, public_access=ACCESS_TYPE_NONE)
        CollectionReference(
            collection=own_collection, system=self.private.uri, expression=self.private.uri, code='p').save()
        with OwnContent().at_request_time(seconds=30) as evaluation:
            members = set(Expansion.build_at_request_time(own_collection, evaluation).concepts.values_list(
                'id', flat=True))
        self.assertEqual(Concept.objects.filter(id__in=members).get().mnemonic, 'p')
        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation, self.assertRaises(PermissionDenied):
            Expansion.build_at_request_time(own_collection, evaluation)


class OwnerEvaluatesReferencesTest(OCLTestCase):
    """Outside a request, what a reference finds is what its collection's owner, an organization or a user, can view,
    whoever created the reference"""

    def setUp(self):
        super().setUp()
        Toggle.objects.update_or_create(
            name=RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE, defaults={'dev': True, 'is_active': True})
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.organization = OrganizationFactory(public_access=ACCESS_TYPE_NONE)
        self.source = OrganizationSourceFactory(organization=self.organization, public_access=ACCESS_TYPE_NONE)
        self.a = ConceptFactory(parent=self.source, mnemonic='a').get_latest_version()
        self.b = ConceptFactory(parent=self.source, mnemonic='b').get_latest_version()
        self.other = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)  # another organization's
        self.x = ConceptFactory(parent=self.other, mnemonic='x').get_latest_version()
        self.other_member = UserProfileFactory()
        self.other.organization.members.add(self.other_member)

    @staticmethod
    def reference(collection, source, concept_version=None, **kwargs):
        """A reference to a code of the source; to its concept version, with a version as its own (resource_version)"""
        version = {'resource_version': concept_version.version} if concept_version else {}
        code = concept_version.mnemonic if concept_version else kwargs.pop('code', None)
        reference = CollectionReference(
            collection=collection, system=source.uri, code=code,
            expression=concept_version.uri if concept_version else source.uri, **version, **kwargs)
        reference.save()
        return reference

    @staticmethod
    def build(collection, default=False, **kwargs):
        """(its members' codes, its unresolved entries) once a stored expansion, its collection's default one or not,
        is built"""
        expansion = ExpansionFactory(collection_version=collection, **kwargs)
        if default:
            collection.expansion_uri = expansion.uri
            collection.save()
        expansion.seed_children(index=False)
        expansion.refresh_from_db()
        return set(expansion.concepts.values_list('mnemonic', flat=True)), expansion.unresolved_repo_versions or []

    def test_a_public_collection_in_a_private_organization_resolves_its_private_source_without_creators(self):
        collection = OrganizationCollectionFactory(organization=self.organization)
        self.reference(collection, self.source, code='a')
        self.reference(collection, self.source, self.b)
        self.assertFalse(collection.references.filter(created_by__isnull=False).exists())
        self.assertEqual(self.build(collection), ({'a', 'b'}, []))

    def test_an_unversioned_reference_into_another_owner_s_private_source_finds_nothing(self):
        """Though its creator can view the source"""
        collection = OrganizationCollectionFactory(organization=self.organization)
        references = [
            self.reference(collection, self.other, code='x', created_by=self.other_member),
            self.reference(collection, self.other, created_by=self.other_member),  # the whole source
            self.reference(collection, self.source, code='a', created_by=self.other_member)]
        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=True):
            self.assertEqual(self.build(collection, default=True)[0], {'a'})
        # written back: not resolved, as a reference evaluated in no source version it can view
        x_code, whole, a_code = CollectionReference.objects.filter(
            id__in=[reference.id for reference in references]).order_by('id')
        for reference in (x_code, whole):
            self.assertIsNone(reference.last_resolved_at, reference.expression)
            self.assertFalse(reference.concepts.exists(), reference.expression)
        self.assertGreater(a_code.last_resolved_at, references[2].last_resolved_at)
        self.assertEqual(set(a_code.concepts.values_list('mnemonic', flat=True)), {'a'})

    def test_a_versioned_reference_into_another_owner_s_private_source_keeps_its_members_as_unresolved(self):
        """What it found when its creator, who can view the source, added it stays, listed as unresolved"""
        collection = OrganizationCollectionFactory(organization=self.organization)
        reference = self.reference(collection, self.other, self.x, created_by=self.other_member)
        reference.concepts.add(self.x)
        self.assertEqual(self.build(collection), ({'x'}, [reference.to_unresolved_resource_version()]))

    def test_a_named_system_it_can_t_view_selects_nothing_from_its_value_sets(self):
        """A reference to the other organization's source and a value set holding concepts of several sources: as the
        other organization's, the two's intersection; as this one's, nothing, never the value set's members alone"""
        public = OrganizationSourceFactory()
        p = ConceptFactory(parent=public, mnemonic='p')
        value_set = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=value_set)
        expansion.concepts.add(p, self.x.versioned_object)
        value_set.expansion_uri = expansion.uri
        value_set.save()
        for owner, members in ((self.organization, set()), (self.other.organization, {'x'})):
            with self.subTest(owner=owner.mnemonic):
                collection = OrganizationCollectionFactory(organization=owner)
                self.reference(collection, self.other, valueset=[value_set.uri], created_by=self.other_member)
                self.assertEqual(self.build(collection)[0], members)

    @patch('core.common.models.batch_index_resources')
    @patch('core.common.tasks.export_collection')
    def test_a_release_auto_expanded_evaluates_its_references_as_its_owner_not_head_s_saved_results(self, *_):
        """A release copies HEAD's references with what each found when it was evaluated as its creator, but its
        autoexpand-* expansion evaluates them again, as its owner, whatever the lock toggle: what's saved but not
        named isn't read"""
        head = OrganizationCollectionFactory(organization=self.organization, autoexpand=True)
        self.reference(head, self.source, code='a')  # its missing creator found nothing
        self.reference(head, self.other, code='x', created_by=self.other_member).concepts.add(self.x)
        public = OrganizationSourceFactory()
        ConceptFactory(parent=public, mnemonic='p')
        saved = ConceptFactory(parent=public, mnemonic='q')  # what's saved, though not what it names
        self.reference(head, public, code='p').concepts.add(saved)
        release = OrganizationCollectionFactory(
            organization=self.organization, mnemonic=head.mnemonic, version='v1', autoexpand=True)

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            seed_children_to_new_version('collection', release.id, False)  # pylint: disable=no-value-for-parameter

        release.refresh_from_db()
        self.assertTrue(release.expansion.is_auto_generated)
        self.assertEqual(set(release.expansion.concepts.values_list('mnemonic', flat=True)), {'a', 'p'})

    def test_an_auto_generated_expansion_evaluates_a_value_set_only_reference_again_as_its_owner(self):
        """With lock and FHIR's rules off, a reference to a private value set of the same organization, with no
        creator: its saved results (none) are its creator's, so it's evaluated against its value set, as get_concepts
        evaluates it"""
        value_set = OrganizationCollectionFactory(organization=self.organization, public_access=ACCESS_TYPE_NONE)
        expansion = ExpansionFactory(collection_version=value_set)
        expansion.concepts.add(self.a.versioned_object)
        value_set.expansion_uri = expansion.uri
        value_set.save()
        collection = OrganizationCollectionFactory(organization=self.organization)
        reference = CollectionReference(collection=collection, expression=value_set.uri, valueset=[value_set.uri])
        reference.save()
        self.assertEqual(set(reference.get_concepts()[0].values_list('mnemonic', flat=True)), {'a'})

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            self.assertEqual(self.build(collection, mnemonic='autoexpand-HEAD')[0], {'a'})

    def test_an_auto_generated_expansion_evaluates_a_cascade_again_when_its_walk_version_is_viewed_otherwise(self):
        """A public source whose release v1, the cascade's walk version, holding c, is private to its organization:
        its member created the reference, and what it saved (c, and d reached in v1) is read only where the
        collection's owner views v1 as they do. Elsewhere it's evaluated again, as its owner, who walks nothing"""
        public = OrganizationSourceFactory(organization=self.other.organization)
        ConceptFactory(parent=public, mnemonic='c').sources.add(OrganizationSourceFactory(
            mnemonic=public.mnemonic, organization=public.organization, version='v1', public_access=ACCESS_TYPE_NONE))
        d = ConceptFactory(parent=public, mnemonic='d')
        cascade = {'method': 'sourcetoconcepts', 'source_version': 'v1'}
        for owner, members in ((self.other.organization, {'c', 'd'}), (self.organization, {'c'})):
            with self.subTest(owner=owner.mnemonic):
                collection = OrganizationCollectionFactory(organization=owner)
                reference = self.reference(
                    collection, public, code='c', cascade=cascade, created_by=self.other_member)
                reference.concepts.add(Concept.objects.get(parent=public, mnemonic='c', id=F('versioned_object_id')), d)
                with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
                    self.assertEqual(self.build(collection, mnemonic='autoexpand-HEAD')[0], members)

    def test_a_cascade_from_a_named_system_checks_only_a_release_holding_its_concept(self):
        """The named system's release v1 is private to its organization and doesn't hold c, the concept the cascade
        starts from, so the cascade never walks it: the saved members (c, d) are read, though only the creator views
        v1"""
        public = OrganizationSourceFactory(organization=self.other.organization)
        ConceptFactory(parent=public, mnemonic='c')
        d = ConceptFactory(parent=public, mnemonic='d')
        OrganizationSourceFactory(
            mnemonic=public.mnemonic, organization=public.organization, version='v1', public_access=ACCESS_TYPE_NONE)
        collection = OrganizationCollectionFactory(organization=self.organization)
        reference = self.reference(
            collection, public, code='c', cascade={'method': 'sourcetoconcepts', 'source_version': 'v1'},
            created_by=self.other_member)
        reference.concepts.add(Concept.objects.get(parent=public, mnemonic='c', id=F('versioned_object_id')), d)

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            self.assertEqual(self.build(collection, mnemonic='autoexpand-HEAD')[0], {'c', 'd'})

    def test_a_value_set_only_cascade_is_evaluated_again_only_when_its_walk_version_is_viewed_otherwise(self):
        """A cascade from a public value set's members, walked in v1, a release of the public source holding them.
        What its creator, a member of the source's organization, saved (c, and d reached in v1) is read while the
        collection's owner views v1 as they do. Once v1 is private to that organization, it's evaluated again, as its
        owner, who walks nothing"""
        public = OrganizationSourceFactory(organization=self.other.organization)
        c = ConceptFactory(parent=public, mnemonic='c')
        d = ConceptFactory(parent=public, mnemonic='d')
        release = OrganizationSourceFactory(mnemonic=public.mnemonic, organization=public.organization, version='v1')
        c.sources.add(release)
        value_set = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=value_set)
        expansion.concepts.add(c)
        value_set.expansion_uri = expansion.uri
        value_set.save()
        for access, members in ((ACCESS_TYPE_VIEW, {'c', 'd'}), (ACCESS_TYPE_NONE, {'c'})):
            with self.subTest(access=access):
                Source.objects.filter(id=release.id).update(public_access=access)
                collection = OrganizationCollectionFactory(organization=self.organization)
                reference = CollectionReference(
                    collection=collection, expression=value_set.uri, valueset=[value_set.uri],
                    cascade={'method': 'sourcetoconcepts', 'source_version': 'v1'}, created_by=self.other_member)
                reference.save()
                reference.concepts.add(c, d)
                with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
                    self.assertEqual(self.build(collection, mnemonic='autoexpand-HEAD')[0], members)

    def test_a_cascade_checks_the_walk_versions_of_the_concepts_it_starts_from(self):
        """A cascade from one code of a public value set, c, walked in v1 of c's public source, which both its creator
        and the collection's owner view: its saved members (c, and d reached in v1) are read, though another concept of
        the value set, which the reference doesn't select, is held by a v1 only the creator views"""
        public = OrganizationSourceFactory(organization=self.other.organization)
        c = ConceptFactory(parent=public, mnemonic='c')
        d = ConceptFactory(parent=public, mnemonic='d')
        c.sources.add(OrganizationSourceFactory(
            mnemonic=public.mnemonic, organization=public.organization, version='v1'))
        unselected = OrganizationSourceFactory(organization=self.other.organization)
        e = ConceptFactory(parent=unselected, mnemonic='e')
        e.sources.add(OrganizationSourceFactory(
            mnemonic=unselected.mnemonic, organization=unselected.organization, version='v1',
            public_access=ACCESS_TYPE_NONE))
        value_set = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=value_set)
        expansion.concepts.add(c, e)
        value_set.expansion_uri = expansion.uri
        value_set.save()
        collection = OrganizationCollectionFactory(organization=self.organization)
        reference = CollectionReference(
            collection=collection, expression=value_set.uri, valueset=[value_set.uri], code='c',
            cascade={'method': 'sourcetoconcepts', 'source_version': 'v1'}, created_by=self.other_member)
        reference.save()
        reference.concepts.add(c, d)

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            self.assertEqual(self.build(collection, mnemonic='autoexpand-HEAD')[0], {'c', 'd'})

    def test_a_user_s_collection_resolves_what_the_user_can_view(self):
        user = UserProfileFactory()
        self.organization.members.add(user)
        collection = UserCollectionFactory(user=user)
        self.reference(collection, self.source, code='a')
        self.reference(collection, self.other, code='x', created_by=self.other_member)
        self.assertEqual(self.build(collection)[0], {'a'})

        self.organization.members.remove(user)
        self.assertEqual(self.build(collection)[0], set())

    def test_a_reference_in_no_collection_yet_is_evaluated_as_its_creator(self):
        reference = CollectionReference(system=self.other.uri, code='x')
        self.assertEqual((reference.evaluator, reference.evaluator_key), (None, None))
        reference.created_by = self.other_member
        self.assertEqual(reference.evaluator, self.other_member)
        self.assertEqual(reference.evaluator_key, (USER_OBJECT_TYPE, self.other_member.id))
        self.assertEqual(set(reference.get_concepts()[0].values_list('mnemonic', flat=True)), {'x'})

        reference.collection = OrganizationCollectionFactory(organization=self.organization)
        self.assertEqual(reference.evaluator, self.organization)
        self.assertEqual(reference.evaluator_key, (ORG_OBJECT_TYPE, self.organization.id))

    def test_an_organization_views_public_versions_and_its_own(self):
        public = OrganizationSourceFactory()
        self.assertTrue(self.source.can_be_viewed_by(self.organization))
        self.assertTrue(public.can_be_viewed_by(self.organization))
        self.assertFalse(self.other.can_be_viewed_by(self.organization))
        self.assertTrue(self.other.can_be_viewed_by(self.other_member))
        self.assertFalse(self.other.can_be_viewed_by(None))


class EvaluationRulesPerRequestTest(OCLAPITestCase):
    """On one deployment, an API request's expansion follows OCL's toggle and a FHIR evaluation its own rules"""

    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory(username='rules')
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.source = OrganizationSourceFactory()
        self.seen = []
        original = ExpansionEvaluation.resolve

        def spy(evaluation, klass, url, namespace=None, version=None):
            self.seen.append(evaluation.fhir_rules)
            return original(evaluation, klass, url, namespace, version)
        self.spy = spy

    def add_through_the_api(self, code):
        concept = ConceptFactory(parent=self.source, mnemonic=code)
        self.seen.clear()
        with patch.object(ExpansionEvaluation, 'resolve', autospec=True, side_effect=self.spy):
            response = self.client.put(
                self.collection.uri + 'references/', {'data': {'concepts': [concept.uri]}},
                HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.seen)
        return set(self.seen)

    def evaluate_for_fhir(self):
        self.seen.clear()
        with patch.object(ExpansionEvaluation, 'resolve', autospec=True, side_effect=self.spy), \
                ExpansionEvaluation(fhir_rules=True).at_request_time(seconds=30) as evaluation:
            Expansion.build_at_request_time(self.collection, evaluation)
        self.assertTrue(self.seen)
        return set(self.seen)

    def test_each_gets_its_own_rules(self):
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.assertEqual(self.add_through_the_api('c1'), {False})
        self.assertEqual(self.evaluate_for_fhir(), {True})

        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(self.add_through_the_api('c2'), {True})
        self.assertEqual(self.evaluate_for_fhir(), {True})


class CodeReferenceBatchTest(OCLTestCase):
    """References to one concept by its code, evaluated together: the same expansion as one at a time"""
    S_URL = 'http://example.org/cs/batch'

    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        source = self.source = OrganizationSourceFactory(canonical_url=self.S_URL)
        concepts = {
            code: ConceptFactory(parent=source, mnemonic=code, retired=code == 'r')
            for code in ('a', 'b', 'c', 'd', 'r', 'a+b')}
        self.v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True,
            canonical_url=self.S_URL)
        self.v2 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True,
            canonical_url=self.S_URL)
        for code in ('a', 'b', 'd', 'r', 'a+b'):
            concepts[code].get_latest_version().sources.add(self.v1)
        # a second version of d in v1 too: the newer one is picked
        ConceptFactory(parent=source, mnemonic='d', versioned_object=concepts['d'], version='d2').sources.add(self.v1)
        newer_a = ConceptFactory(parent=source, mnemonic='a', versioned_object=concepts['a'], version='a2')
        newer_a.sources.add(self.v2)
        concepts['c'].get_latest_version().sources.add(self.v2)
        MappingFactory(parent=source, from_concept=concepts['a'], to_concept=concepts['c'])
        self.private = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        ConceptFactory(parent=self.private, mnemonic='p')

        self.collection = OrganizationCollectionFactory(canonical_url='http://example.org/vs/batch')
        for kwargs in (
                {'code': 'a'}, {'code': 'b', 'version': 'v1'}, {'code': 'd', 'version': 'v1'},
                {'code': 'c', 'version': 'HEAD'}, {'code': 'missing'}, {'code': 'a', 'version': 'v9'},
                {'code': 'p', 'system': self.private.uri}, {'code': 'r', 'version': 'v1'},
                {'code': 'a', 'cascade': 'sourcetoconcepts', 'version': 'HEAD'}, {'code': 'a%2Bb', 'version': 'v1'},
                {'code': 'b', 'version': 'v1', 'include': False}, {'code': 'a', 'system': self.S_URL},
                {'code': 'c', 'system': f'{self.S_URL}|v2'}, {'code': 'b'},
                # reads the expansion being built: what came before it is in
                {'system': None, 'valueset': [self.collection.uri]}, {'code': 'c'}, {'code': 'c', 'version': 'HEAD'},
                {'code': 'd', 'version': 'v1', 'include': False}, {'code': 'missing', 'include': False},
                {'code': 'c', 'version': 'HEAD', 'include': False, 'cascade': 'sourcetoconcepts'},
                {'code': 'r', 'version': 'v1', 'include': False},
                {'code': 'p', 'system': self.private.uri, 'include': False}):
            kwargs = {'system': source.uri, **kwargs}
            CollectionReference(
                collection=self.collection, expression=kwargs['system'] or kwargs['valueset'][0], created_by=self.user,
                **kwargs).save()
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()

    def snapshot(self, batched, parameters=None, added=()):
        """
        What a rebuild of the default expansion makes and records, rolled back. With `added` (references' fields),
        what adding those to it afterwards makes, as PUT .../references/ does: is_adding_all=False, the collection's
        exclusions evaluated again with them
        """
        one_at_a_time = patch.object(
            CollectionReference, 'is_plain_code_reference', new_callable=PropertyMock, return_value=False)
        with transaction.atomic(), (nullcontext() if batched else one_at_a_time), \
                patch.object(Expansion, 'index_resources') as index_resources, \
                patch.object(Expansion, 'full_index_resources'), \
                patch('core.common.models.batch_index_resources') as index_excluded:
            expansion = Expansion.objects.get(id=self.expansion.id)
            expansion.parameters = parameters or {}
            references = list(self.collection.references.order_by('id'))
            expansion.add_references(references, index=True, is_adding_all=True, force_reevaluate=True)
            labels = {}  # the references added: by position, as each snapshot adds its own
            if added:
                index_resources.reset_mock()
                index_excluded.reset_mock()
                references = [self.reference(**kwargs) for kwargs in added]
                labels = {ref.id: f'added {position}' for position, ref in enumerate(references)}
                expansion.add_references(references)
            stored = {
                labels.get(ref.id, ref.id): ref
                for ref in CollectionReference.objects.filter(collection=self.collection)}
            snapshot = {
                'concepts': sorted(expansion.concepts.values_list('id', flat=True)),
                'mappings': sorted(expansion.mappings.values_list('id', flat=True)),
                'unresolved': expansion.unresolved_repo_versions,
                'versions': {
                    relation: sorted(getattr(expansion, relation).values_list('id', flat=True))
                    for relation in Expansion.REPO_VERSION_RELATIONS},
                'reasons': [(labels.get(ref.id, ref.id), ref.unresolved_reason) for ref in references],
                'written_back': [
                    (label, sorted(ref.concepts.values_list('id', flat=True)),
                     sorted(ref.mappings.values_list('id', flat=True)), ref.last_resolved_at is None)
                    for label, ref in sorted(stored.items(), key=lambda item: str(item[0]))],
                'indexed': [[sorted(ids) for ids in call.args] for call in index_resources.call_args_list],
                'indexed_excluded': sorted({
                    (call.args[0], concept_id) for call in index_excluded.call_args_list
                    for concept_id in call.args[1]['id__in']}),
            }
            transaction.set_rollback(True)
        return snapshot

    def reference(self, **kwargs):
        kwargs = {'system': self.source.uri, **kwargs}
        reference = CollectionReference(
            collection=self.collection, expression=kwargs['system'], created_by=self.user, **kwargs)
        reference.save()
        return reference

    def assert_same_either_way(self, parameters=None, added=()):
        batched = self.snapshot(True, parameters, added)
        self.assertEqual(batched, self.snapshot(False, parameters, added))
        return batched

    def test_the_same_expansion(self):
        snapshot = self.assert_same_either_way()
        self.assertEqual(
            set(Concept.objects.filter(id__in=snapshot['concepts']).values_list('mnemonic', flat=True)),
            {'a', 'a+b'})  # b, d and r excluded by code, c by the cascade exclusion
        self.assertIn(REFERENCE_FOUND_NOTHING, dict(snapshot['reasons']).values())

    def test_the_same_expansion_with_active_only(self):
        snapshot = self.assert_same_either_way({'activeOnly': True})
        self.assertIn(REFERENCE_EXCLUDED_BY_PARAMETERS, dict(snapshot['reasons']).values())

    def test_the_same_expansion_with_system_version(self):
        self.assert_same_either_way({'system-version': f'{self.S_URL}|v1'})

    def test_the_same_expansion_when_a_parameter_reads_the_expansion_being_built(self):
        # exclude-system naming the collection itself: a concept its first reference added excludes it for the next
        snapshot = self.assert_same_either_way({'exclude-system': 'http://example.org/vs/batch'})
        self.assertIn(REFERENCE_EXCLUDED_BY_PARAMETERS, dict(snapshot['reasons']).values())

    def test_the_same_expansion_with_a_text_filter_and_a_parameter_that_reads_members(self):
        def text_filter(parameter, queryset, is_concept_queryset):  # pylint: disable=unused-argument
            # as the search index answers it: the ids it matched, read then, as a new query
            return queryset.model.objects.filter(
                id__in=set(queryset.exclude(mnemonic='r').values_list('id', flat=True)))

        with patch.object(ExpansionTextFilterParameter, 'apply', autospec=True, side_effect=text_filter):
            snapshot = self.assert_same_either_way({'exclude-system': 'http://example.org/vs/batch', 'filter': 'x'})
        self.assertTrue(snapshot['indexed'][0][0])

    @override_settings(TEST_MODE=False)
    def test_an_indexed_build_queues_what_its_code_exclusions_removed(self):
        with patch('core.common.models.batch_index_resources') as task, \
                patch.object(Expansion, 'index_resources'), patch.object(Expansion, 'full_index_resources'):
            task.apply_async.side_effect = lambda args, **kwargs: json.dumps(args)  # as Celery sends it
            with self.captureOnCommitCallbacks(execute=True):
                Expansion.objects.get(id=self.expansion.id).add_references(
                    list(self.collection.references.order_by('id')), index=True, is_adding_all=True,
                    force_reevaluate=True)
        queued = [call.args[0] for call in task.apply_async.call_args_list]
        self.assertIn('concept', [resource for resource, _ in queued])
        self.assertTrue(all(isinstance(filters['id__in'], list) for _, filters in queued))

    def test_the_same_expansion_when_code_references_are_added_to_it(self):
        """PUT .../references/ on a built expansion: new code references, with the collection's code exclusions and
        its cascade exclusion (of c) evaluated again"""
        added = (
            {'code': 'a', 'version': 'v2'}, {'code': 'b', 'version': 'v1'}, {'code': 'c', 'version': 'v2'},
            {'code': 'c', 'system': self.S_URL}, {'code': 'd', 'version': 'v1'}, {'code': 'missing-too'},
            {'code': 'a%2Bb'})
        snapshot = self.assert_same_either_way(added=added)
        members = set(Concept.objects.filter(id__in=snapshot['concepts']).values_list('mnemonic', 'version'))
        self.assertIn(('a', 'a2'), members)  # added
        self.assertFalse({code for code, _ in members} & {'b', 'c', 'd'})  # excluded again
        self.assertIn(REFERENCE_FOUND_NOTHING, dict(snapshot['reasons']).values())

    def test_the_same_expansion_when_code_references_are_added_under_system_version(self):
        self.assert_same_either_way({'system-version': f'{self.S_URL}|v1'}, added=({'code': 'a'}, {'code': 'c'}))

    def test_the_same_expansion_when_not_written_back(self):
        self.collection.expansion_uri = None
        self.collection.save()
        self.assert_same_either_way()

    def test_code_references_to_one_version_are_found_in_one_query(self):
        with CaptureQueriesContext(connection) as queries:
            snapshot = self.snapshot(True)
        lookups = [query['sql'] for query in queries.captured_queries if '"concepts"."mnemonic" IN' in query['sql']]
        one_by_one = [
            query['sql'] for query in queries.captured_queries if '"concepts"."mnemonic" = ' in query['sql'] and
            "'a'" not in query['sql'] and "'c'" not in query['sql']]  # the cascades' own, 'a' and 'c', only
        # one query per source version, for every code, however the code references are split into runs by the
        # others between them: v1, v2 and HEAD (p's source is private)
        self.assertEqual(len(lookups), 3, lookups)
        self.assertEqual(one_by_one, [])
        self.assertTrue(snapshot['indexed_excluded'])

    def test_code_references_ask_for_the_rules_once(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')

        def add(code):
            CollectionReference(
                collection=collection, expression=self.source.uri, system=self.source.uri, code=code, version='v1',
                created_by=self.user).save()

        def build():
            """(how often the build reads OCL's toggle for FHIR's rules, how many queries it runs, its codes)"""
            with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle_get, \
                    CaptureQueriesContext(connection) as queries:
                expansion.add_references(
                    collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True)
            reads = [call.args[0] for call in toggle_get.call_args_list].count(EXPANSION_FHIR_RULES_TOGGLE)
            return reads, len(queries), set(expansion.concepts.values_list('mnemonic', flat=True))

        add('a')
        add('b')
        build()  # later builds clear what the one before found
        reads, queries, codes = build()
        self.assertEqual((reads, codes), (1, {'a', 'b'}))  # to record which rules it was built under
        Source.objects.filter(id=self.v1.id).update(case_sensitive=False)
        self.assertEqual(build(), (1, queries, {'a', 'b'}))  # every code matches exactly: nothing more is asked
        add('A')
        reads, _, codes = build()
        self.assertEqual((reads, codes), (1, {'a', 'b'}))  # the rules are off: no match ignoring case

    def test_a_source_that_is_not_case_sensitive_is_searched_ignoring_case_once(self):
        Source.objects.filter(id=self.v1.id).update(case_sensitive=False)
        collection = OrganizationCollectionFactory()
        # the cascade between them, which finds nothing in v1: two runs of code references
        for kwargs in ({'code': 'A'}, {'code': 'c', 'cascade': 'sourcetoconcepts'}, {'code': 'B'}, {'code': 'D'}):
            CollectionReference(
                collection=collection, expression=self.source.uri, system=self.source.uri, version='v1',
                created_by=self.user, **kwargs).save()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        with CaptureQueriesContext(connection) as queries:
            expansion.add_references(
                list(collection.references.order_by('id')), index=False, is_adding_all=True, force_reevaluate=True,
                evaluation=ExpansionEvaluation(fhir_rules=True))
        self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'a', 'b', 'd'})
        folded = [query for query in queries.captured_queries if 'LOWER("concepts"."mnemonic")' in query['sql']]
        self.assertEqual(len(folded), 1, folded)

    def test_without_the_rules_no_source_is_asked_whether_it_is_case_sensitive(self):
        collection = OrganizationCollectionFactory()
        for version in ('v1', 'v2'):
            CollectionReference(
                collection=collection, expression=self.source.uri, system=self.source.uri, version=version,
                code='nothing', created_by=self.user).save()
        Source.objects.filter(id=self.source.id).update(case_sensitive=False)  # the releases say nothing: HEAD does
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        with patch('core.collections.filters.codes_ignore_case', return_value=True) as asked:
            expansion.add_references(
                collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True,
                evaluation=ExpansionEvaluation(fhir_rules=False))
        self.assertEqual(asked.call_count, 0)

    def test_each_version_is_searched_only_for_its_own_source_s_codes(self):
        other = OrganizationSourceFactory()
        ConceptFactory(parent=other, mnemonic='o')
        self.reference(system=other.uri, code='o')
        with CaptureQueriesContext(connection) as queries:
            snapshot = self.snapshot(True)
        lookups = [query['sql'] for query in queries.captured_queries if '"concepts"."mnemonic" IN' in query['sql']]
        others = [sql for sql in lookups if f'"concepts_sources"."source_id" = {other.id}' in sql]
        self.assertEqual(len(others), 1, lookups)
        self.assertNotIn("'a'", others[0])
        self.assertEqual([sql for sql in lookups if "'o'" in sql], others)
        self.assertIn(Concept.objects.get(parent=other, mnemonic='o', id=F('versioned_object_id')).id,
                      snapshot['concepts'])

    def test_a_stored_build_reads_its_owner_once_for_ten_or_forty_code_references(self):
        source = OrganizationSourceFactory()
        counts = []
        for count in (10, 40):
            collection = OrganizationCollectionFactory()
            for index in range(count):
                ConceptFactory(parent=source, mnemonic=f'u{count}-{index}')
                CollectionReference(
                    collection=collection, system=source.uri, expression=source.uri, code=f'u{count}-{index}',
                    created_by=self.user).save()
            expansion = ExpansionFactory(collection_version=collection)
            with CaptureQueriesContext(connection) as queries:
                expansion.seed_children(index=False)
            self.assertEqual(expansion.concepts.count(), count)
            counts.append(len([query for query in queries.captured_queries if any(
                table in query['sql'] for table in ('"users_userprofile"', '"orgs_organization"'))]))
        self.assertEqual(counts[0], counts[1])

    def test_a_request_time_build_runs_as_many_queries_for_ten_or_forty_code_references_to_a_release(self):
        """Whether the caller can view the release is read once, not per reference"""
        source = OrganizationSourceFactory()
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='r1', released=True)
        counts = []
        for count in (10, 40):
            collection = OrganizationCollectionFactory()
            for index in range(count):
                ConceptFactory(parent=source, mnemonic=f'r{count}-{index}').get_latest_version().sources.add(release)
                CollectionReference(
                    collection=collection, system=source.uri, expression=source.uri, code=f'r{count}-{index}',
                    version='r1').save()
            with ExpansionEvaluation().at_request_time(seconds=30) as evaluation, \
                    CaptureQueriesContext(connection) as queries:
                self.assertEqual(Expansion.build_at_request_time(collection, evaluation).concepts.count(), count)
            counts.append(len(queries.captured_queries))
        self.assertEqual(counts[0], counts[1])

    def test_a_request_time_build_runs_as_many_queries_for_ten_or_forty_code_references(self):
        source = OrganizationSourceFactory()
        counts = []
        for count in (10, 40):
            collection = OrganizationCollectionFactory()
            for index in range(count):
                ConceptFactory(parent=source, mnemonic=f'n{count}-{index}')
                CollectionReference(
                    collection=collection, system=source.uri, expression=source.uri, code=f'n{count}-{index}').save()
            with ExpansionEvaluation().at_request_time(seconds=30) as evaluation, \
                    CaptureQueriesContext(connection) as queries:
                self.assertEqual(Expansion.build_at_request_time(collection, evaluation).concepts.count(), count)
            counts.append(len(queries.captured_queries))
        self.assertEqual(counts[0], counts[1])


class LinkSequenceCheckTest(OCLTestCase):
    """A rollback gives back none of the ids a request-time evaluation used: its 32-bit link tables are checked"""

    def test_usage_of_each_link_table(self):
        usage = link_sequence_usage()
        self.assertEqual(set(usage), set(LINK_SEQUENCE_TABLES))
        for table, used in usage.items():
            self.assertTrue(0 <= used < 1, (table, used))

    def test_the_listed_tables_have_32_bit_ids(self):
        with connection.cursor() as cursor:
            for table in LINK_SEQUENCE_TABLES:
                cursor.execute(
                    "SELECT data_type FROM information_schema.columns WHERE table_name = %s AND column_name = 'id'",
                    [table])
                self.assertEqual(cursor.fetchone(), ('integer',), table)

    def test_every_32_bit_id_table_a_request_time_build_writes_is_listed(self):
        source = OrganizationSourceFactory()
        parent = ConceptFactory(parent=source, mnemonic='parent')
        child = ConceptFactory(parent=source, mnemonic='child')
        MappingFactory(parent=source, from_concept=child, to_concept=parent)
        valueset = OrganizationCollectionFactory()
        valueset_expansion = ExpansionFactory(collection_version=valueset)
        valueset.expansion_uri = valueset_expansion.uri
        valueset.save()
        valueset_expansion.concepts.add(parent, child)
        collection = OrganizationCollectionFactory()
        for kwargs in (
                {'code': 'child', 'cascade': 'sourcetoconcepts'}, {'code': 'parent'},
                {'valueset': [valueset.uri]}, {'code': 'child', 'include': False}):
            CollectionReference(collection=collection, system=source.uri, expression=source.uri, **kwargs).save()

        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation, \
                CaptureQueriesContext(connection) as queries:
            Expansion.build_at_request_time(collection, evaluation, {'system-version': source.uri})
        written = {
            query['sql'].split('"')[1] for query in queries.captured_queries if query['sql'].startswith('INSERT')}
        self.assertIn('collection_expansions_concepts', written)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.columns WHERE column_name = 'id' AND data_type = 'integer' "
                "AND table_name = ANY(%s)", [list(written)])
            self.assertEqual({row[0] for row in cursor.fetchall()} - set(LINK_SEQUENCE_TABLES), set())

    def test_a_sequence_never_used_counts_as_none_used(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE evaluation_unused_links (id serial PRIMARY KEY)')
        with patch('core.collections.evaluation.LINK_SEQUENCE_TABLES', ('evaluation_unused_links',)):
            self.assertEqual(link_sequence_usage(), {'evaluation_unused_links': 0})

    def test_a_sequence_this_role_can_t_read_counts_as_unknown(self):
        """Its last value is hidden too: not 0% used"""
        with connection.cursor() as cursor:
            cursor.execute('CREATE ROLE evaluation_no_sequences NOLOGIN')
            cursor.execute('SET ROLE evaluation_no_sequences')
            try:
                usage = link_sequence_usage()
            finally:
                cursor.execute('RESET ROLE')
        self.assertEqual(set(usage), set(LINK_SEQUENCE_TABLES))
        self.assertEqual(set(usage.values()), {None})

    def test_no_request_time_evaluation_opens_when_a_sequence_can_t_be_read(self):
        with patch('core.collections.evaluation.link_sequence_usage', return_value={'concepts_sources': None}), \
                self.assertRaisesMessage(EvaluationUnavailable, 'concepts_sources'):
            with ExpansionEvaluation().at_request_time(seconds=30):
                raise AssertionError('never opened')

    def test_no_request_time_evaluation_opens_near_the_limit(self):
        with patch('core.collections.evaluation.link_sequence_usage', return_value={'concepts_sources': 0.91}), \
                self.assertRaisesMessage(EvaluationUnavailable, 'concepts_sources'):
            with ExpansionEvaluation().at_request_time(seconds=30):
                raise AssertionError('never opened')


class NarrowedEvaluationTest(OCLTestCase):
    """An evaluation narrowed to some codes: each reference selects only its concepts with those codes"""

    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory()
        for code, concept_class in (('c1', 'Drug'), ('c2', 'Drug'), ('c3', 'Test'), ('c4', 'Drug')):
            ConceptFactory(parent=self.source, mnemonic=code, concept_class=concept_class)
        self.collection = OrganizationCollectionFactory()

    def reference(self, **kwargs):
        CollectionReference(
            collection=self.collection, system=self.source.uri, expression=self.source.uri, **kwargs).save()

    def members(self, codes=None, fhir_rules=True):
        with ExpansionEvaluation(fhir_rules=fhir_rules).at_request_time(seconds=30) as evaluation:
            with evaluation.narrowed_to(codes):
                expansion = Expansion.build_at_request_time(self.collection, evaluation)
                found = set(expansion.concepts.values_list('mnemonic', flat=True))
            self.assertIsNone(evaluation.codes)
        return found

    def test_a_whole_source_and_a_filter_select_only_the_codes_asked_about(self):
        self.reference()
        self.assertEqual(self.members(), {'c1', 'c2', 'c3', 'c4'})
        self.assertEqual(self.members({'c3', 'missing'}), {'c3'})
        self.collection.references.all().delete()
        self.reference(filter=[{'property': 'concept_class', 'op': '=', 'value': 'Drug'}])
        self.assertEqual(self.members(), {'c1', 'c2', 'c4'})
        self.assertEqual(self.members({'c2', 'c3'}), {'c2'})

    def test_exclusions_and_code_references_apply_as_without_narrowing(self):
        self.reference()
        self.reference(code='c2', include=False)
        self.reference(filter=[{'property': 'concept_class', 'op': '=', 'value': 'Test'}], include=False)
        self.assertEqual(self.members(), {'c1', 'c4'})
        self.assertEqual(self.members({'c1', 'c2', 'c3'}), {'c1'})
        self.collection.references.all().delete()
        for code in ('c3', 'c4'):
            self.reference(code=code)
        self.assertEqual(self.members(), {'c3', 'c4'})
        self.assertEqual(self.members({'c4'}), {'c4'})  # a reference to another code selects nothing
        self.assertEqual(self.members({'C4'}), {'c4'})  # kept in any case: the caller matches the case it means
        self.assertEqual(self.members({'c1'}), set())

    def test_codes_ignore_case_where_the_rules_and_the_source_say_so(self):
        self.reference()
        self.assertEqual(self.members({'C1'}), set())
        Source.objects.filter(id=self.source.id).update(case_sensitive=False)
        self.assertEqual(self.members({'C1'}), {'c1'})
        self.assertEqual(self.members({'C1'}, fhir_rules=False), set())

    def test_a_reference_to_value_sets_alone_is_narrowed_ignoring_case(self):
        """Its concepts may come from several sources, so no source says how to compare codes: the narrowing keeps
        any case, and what it's narrowed for matches exactly"""
        concept = Concept.objects.get(parent=self.source, mnemonic='c1', id=F('versioned_object_id'))
        other = OrganizationCollectionFactory(organization=self.source.organization)
        release = OrganizationCollectionFactory(
            mnemonic=other.mnemonic, organization=other.organization, version='v1', released=True)
        expansion = ExpansionFactory(collection_version=release, mnemonic='e1')
        release.expansion_uri = expansion.uri
        release.save()
        expansion.concepts.add(concept)
        CollectionReference(collection=self.collection, expression=release.uri, valueset=[release.uri]).save()
        self.assertEqual(self.members({'C1'}), {'c1'})
        self.assertEqual(self.members({'c2'}), set())

    def test_a_cascade_starts_from_all_it_selects_and_what_it_reaches_is_narrowed(self):
        """A reference to c1 that cascades to the concept its mapping reaches (c2): narrowed to c2, it still starts from
        c1, and what it reaches is narrowed"""
        c1, c2 = (Concept.objects.get(parent=self.source, mnemonic=code, id=F('versioned_object_id')) for code in
                  ('c1', 'c2'))
        MappingFactory(from_concept=c1, to_concept=c2, parent=self.source)
        self.reference(code='c1', cascade='sourcetoconcepts')
        self.assertEqual(self.members(), {'c1', 'c2'})
        self.assertEqual(self.members({'c2'}), {'c2'})
        self.assertEqual(self.members({'c1'}), {'c1'})

    def test_a_pinned_concept_version_narrowed_away_selects_nothing_and_is_not_unresolved(self):
        """Narrowed away, a reference to a concept version selects nothing, as it would were its selection narrowed:
        not a version its source doesn't hold, whose saved concepts would be read instead"""
        Toggle.objects.update_or_create(
            name=RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE, defaults={'dev': True, 'is_active': True})
        c1 = Concept.objects.get(parent=self.source, mnemonic='c1', id=F('versioned_object_id'))
        self.reference(code='c1', resource_version=c1.get_latest_version().version)
        for codes, members in (({'c2'}, set()), ({'c1'}, {'c1'}), (None, {'c1'})):
            with self.subTest(codes=codes):
                with ExpansionEvaluation(fhir_rules=True).at_request_time(seconds=30) as evaluation:
                    with evaluation.narrowed_to(codes):
                        expansion = Expansion.build_at_request_time(self.collection, evaluation)
                        self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), members)
                        self.assertEqual(expansion.unresolved_repo_versions or [], [])

    def test_a_pinned_concept_version_in_another_case_is_not_narrowed_away(self):
        """Narrowed to C1 in a case-sensitive source, a reference to a version of c1 is kept, in any case, for the
        caller to match the case it means: not recorded as a version its source doesn't hold"""
        Toggle.objects.update_or_create(
            name=RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE, defaults={'dev': True, 'is_active': True})
        c1 = Concept.objects.get(parent=self.source, mnemonic='c1', id=F('versioned_object_id'))
        self.reference(code='c1', resource_version=c1.get_latest_version().version)
        with ExpansionEvaluation(fhir_rules=True).at_request_time(seconds=30) as evaluation:
            with evaluation.narrowed_to({'C1'}):
                expansion = Expansion.build_at_request_time(self.collection, evaluation)
                self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'c1'})
                self.assertEqual(expansion.unresolved_repo_versions or [], [])

    def test_an_exclusion_is_narrowed_in_any_case(self):
        """HEAD ignores case and its release v1 doesn't: the whole of v1 excluded removes c1 from HEAD's members, and
        still does narrowed to C1, which HEAD's include keeps"""
        Source.objects.filter(id=self.source.id).update(case_sensitive=False)
        release = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version='v1', case_sensitive=True)
        Concept.objects.get(parent=self.source, mnemonic='c1', id=F('versioned_object_id')).get_latest_version() \
            .sources.add(release)
        self.reference()
        self.reference(version='v1', include=False)
        self.assertEqual(self.members(), {'c2', 'c3', 'c4'})
        self.assertEqual(self.members({'C1'}), set())

    def test_a_batch_evaluated_again_under_another_narrowing_finds_only_what_it_keeps(self):
        """Evaluated narrowed to c2, then to c1, a batch gives the reference to c2 nothing the second time, though its
        first search found the concept"""
        evaluation = ExpansionEvaluation(fhir_rules=True)
        reference = CollectionReference(
            collection=self.collection, system=self.source.uri, expression=self.source.uri, code='c2')
        reference.set_evaluation(evaluation)
        batch = CodeReferenceBatch([reference], evaluation=evaluation)
        batch.add(reference, [self.source])
        with evaluation.narrowed_to({'c2'}):
            self.assertEqual(len(batch.evaluate()[0][2]), 1)
        with evaluation.narrowed_to({'c1'}):
            self.assertEqual(batch.evaluate()[0][2], set())
