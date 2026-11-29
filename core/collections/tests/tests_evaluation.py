import time

from django.core.cache import cache
from django.db import connection, transaction
from django.test import override_settings
from mock import patch

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.collections.evaluation import ExpansionEvaluation, EvaluationTooCostly
from core.collections.models import CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory, UserCollectionFactory
from core.common.tasks import delete_s3_objects
from core.common.tests import OCLTestCase, OCLAPITestCase
from core.common.tests_side_effects import REFUSING_LOCMEM
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.side_effects import SideEffectRefused
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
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

    def test_split_version(self):
        split = ExpansionEvaluation.split_version
        self.assertEqual(split('http://a.org/cs|1.0'), ('http://a.org/cs', '1.0'))
        self.assertEqual(split('http://a.org/cs|1.0', '2.0'), ('http://a.org/cs', '2.0'))
        self.assertEqual(split('http://a.org/cs', '2.0'), ('http://a.org/cs', '2.0'))
        self.assertEqual(split('http://a.org/cs|'), ('http://a.org/cs', None))
        # as written: an OCL path, whose version may be in the path, and what the resolver refuses
        self.assertEqual(split('/orgs/O/sources/S/|v1'), ('/orgs/O/sources/S/|v1', None))
        self.assertEqual(split('/orgs/O/sources/S/v1/'), ('/orgs/O/sources/S/v1/', None))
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

    def test_seed_children_passes_the_evaluation_on(self):
        evaluation = ExpansionEvaluation()
        with patch.object(Expansion, 'add_references') as add_references:
            self.expansion.seed_children(index=False, evaluation=evaluation)

        self.assertIs(add_references.call_args.kwargs['evaluation'], evaluation)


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

    def test_rebuilding_a_default_expansion_writes_nothing_back_and_marks_no_health(self):
        reference = self.collection.references.get(code='c2', include=True)
        resolved_at = CollectionReference.objects.get(id=reference.id).last_resolved_at
        reference.concepts.clear()
        revision = Expansion.objects.get(id=self.expansion.id).health_revision

        with ExpansionEvaluation().at_request_time(seconds=30) as evaluation, \
                patch.object(Expansion, 'index_resources') as index_resources, \
                patch.object(Expansion, 'full_index_resources') as full_index_resources:
            expansion = Expansion.objects.get(id=self.expansion.id)
            expansion.seed_children(index=True, force_reevaluate=True, evaluation=evaluation)
            self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), self.members)
            self.assertEqual(reference.concepts.count(), 0)
            self.assertEqual(CollectionReference.objects.get(id=reference.id).last_resolved_at, resolved_at)
            self.assertEqual(Expansion.objects.get(id=self.expansion.id).health_revision, revision)
        index_resources.assert_not_called()
        full_index_resources.assert_not_called()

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

    def test_an_on_commit_hook_is_refused(self):
        def hook():
            raise AssertionError('never run')

        pending = len(connection.run_on_commit)
        with self.assertRaises(SideEffectRefused), ExpansionEvaluation().at_request_time(seconds=30):
            transaction.on_commit(hook)
        self.assertEqual(len(connection.run_on_commit), pending)

    @override_settings(TEST_MODE=False)
    def test_an_on_commit_hook_is_dropped_in_production(self):
        pending = len(connection.run_on_commit)
        with self.assertLogs('core.side_effects', 'ERROR'), ExpansionEvaluation().at_request_time(seconds=30):
            transaction.on_commit(lambda: None)
        self.assertEqual(len(connection.run_on_commit), pending)

    def test_each_statement_gets_the_time_left(self):
        def statement_timeout():
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('statement_timeout')")
                return cursor.fetchone()[0]

        outside = statement_timeout()
        with ExpansionEvaluation().at_request_time(seconds=30):
            first = statement_timeout()
            time.sleep(0.05)
            second = statement_timeout()
        self.assertTrue(first.endswith('ms') or first.endswith('s'), first)
        self.assertLessEqual(to_ms(first), 30000)
        self.assertLess(to_ms(second), to_ms(first))
        self.assertEqual(statement_timeout(), outside)

    def test_a_statement_past_the_deadline_is_cancelled_as_too_costly(self):
        with self.assertRaises(EvaluationTooCostly), ExpansionEvaluation().at_request_time(seconds=0.3):
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_sleep(3)')
        self.assertTrue(Expansion.objects.filter(id=self.expansion.id).exists())  # the connection works on

    def test_no_time_left_is_too_costly_before_a_statement_runs(self):
        with self.assertRaises(EvaluationTooCostly), ExpansionEvaluation().at_request_time(seconds=30) as evaluation:
            evaluation.deadline = time.monotonic()
            Expansion.objects.count()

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
        original = CollectionReference.get_concepts

        def spy(reference, system_version=None):
            self.seen.append(reference.evaluation.fhir_rules)
            return original(reference, system_version)
        self.spy = spy

    def add_through_the_api(self, code):
        concept = ConceptFactory(parent=self.source, mnemonic=code)
        self.seen.clear()
        with patch.object(CollectionReference, 'get_concepts', autospec=True, side_effect=self.spy):
            response = self.client.put(
                self.collection.uri + 'references/', {'data': {'concepts': [concept.uri]}},
                HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.seen)
        return set(self.seen)

    def evaluate_for_fhir(self):
        self.seen.clear()
        with patch.object(CollectionReference, 'get_concepts', autospec=True, side_effect=self.spy), \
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
