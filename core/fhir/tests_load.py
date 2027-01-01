"""Only a few heavy FHIR requests run at once on an API task (core.fhir.load), whoever sends them."""
import time
from unittest.mock import Mock, patch

import redis
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings

from core.capacity.limiter import FhirGate, RedisLanes, get_task_id
from core.capacity.tests.tests import CapacityTestMixin
from core.common.tests import OCLAPITestCase
from core.fhir import load, outcomes
from core.users.tests.factories import UserProfileFactory


class FhirLoadTestMixin(CapacityTestMixin):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.configure(fhir={'mode': 'enforce', 'per_task': 2, 'quick_ms': 50})

    def request(self, user=None):
        request = RequestFactory().get('/fhir/ValueSet/$expand')
        request.user = user or self.user
        return request

    def fill(self, count=2):
        """Heavy requests of others, running: they hold this many slots"""
        gates = [FhirGate(self.request(UserProfileFactory())).acquire() for _ in range(count)]
        self.gates += gates
        return gates


def heavy():
    """An operation that runs until its time limit, as core.fhir's do"""
    deadline = load.deadline_in(100, time.monotonic())
    while time.monotonic() < deadline:
        time.sleep(0.005)
    raise outcomes.TooCostlyError()


@override_settings(FHIR_SEARCH_TIMEOUT_MS=5000, FHIR_TX_TIME_LIMIT_MS=10000)  # a quick run is at most half of either
class WithinCapacityTest(FhirLoadTestMixin, OCLAPITestCase):
    def quick_runs(self):
        return [line for line in self.lines() if line['event'] == 'ocl_fhir_quick_run']

    def run_heavy(self, user=None):
        """How a heavy request ends, and after how long"""
        started = time.monotonic()
        with self.assertRaises(outcomes.FhirError) as caught:
            load.within_capacity(self.request(user), heavy)
        return caught.exception, time.monotonic() - started

    def test_one_with_a_slot_has_its_full_time(self):
        self.fill(1)
        error, seconds = self.run_heavy()
        self.assertIsInstance(error, outcomes.TooCostlyError)
        self.assertGreaterEqual(seconds, 0.1)
        self.assertEqual(self.lines(), [])  # no log line for one that found a slot
        self.fill(1)
        self.assertFalse(self.gates[-1].refused)  # it gave its slot back

    def test_with_one_slot_a_second_heavy_one_waits_until_it_is_free(self):
        self.configure(fhir={'per_task': 1})
        gate, = self.fill(1)
        self.assertIsInstance(self.run_heavy()[0], outcomes.BusyError)
        gate.release()
        self.assertFalse(self.fill(1)[0].refused)

    def test_a_quick_one_is_answered_with_every_slot_taken(self):
        self.fill()
        for _ in range(5):
            self.assertEqual(load.within_capacity(self.request(), lambda: 'answered'), 'answered')
        self.assertEqual([line['result'] for line in self.quick_runs()], ['answered'] * 5)
        self.assertEqual(self.lines(), self.quick_runs())

    def test_each_quick_run_writes_how_it_ended_and_its_time(self):
        gates = self.fill()
        self.run_heavy()
        line, = self.quick_runs()
        self.assertGreaterEqual(line.pop('ms'), 50)
        self.assertEqual(line, {
            'event': 'ocl_fhir_quick_run', 'result': 'refused', 'endpoint': 'fhir $expand', 'quick_ms': 50,
            'per_task': 2, 'task': get_task_id()})
        self.run_heavy()  # told to wait: no quick run

        def invalid():
            raise outcomes.InvalidError()

        def frees_a_slot():
            gates[0].release()
            heavy()
        for answer, error in ((invalid, outcomes.InvalidError), (frees_a_slot, outcomes.TooCostlyError)):
            with self.assertRaises(error):
                load.within_capacity(self.request(UserProfileFactory()), answer)
        self.assertEqual([line['result'] for line in self.quick_runs()], ['refused', 'answered', 'found-slot'])

    def test_a_quick_run_s_line_has_the_limits_it_ran_under(self):
        """Whatever the retry finds: new limits, or no Redis to count by"""
        def changes_the_limits():
            self.configure(fhir={'per_task': 1, 'quick_ms': 40})
            heavy()

        def loses_redis():
            patch.object(RedisLanes, 'run_script', side_effect=redis.ConnectionError('down')).start()
            heavy()
        self.fill()
        for answer, error, expected in ((changes_the_limits, outcomes.BusyError, ('refused', 2, 50)),
                                        (loses_redis, outcomes.TooCostlyError, ('uncounted', 1, 40))):
            with self.assertRaises(error):
                load.within_capacity(self.request(UserProfileFactory()), answer)
            line = self.quick_runs()[-1]
            self.assertEqual((line['result'], line['per_task'], line['quick_ms']), expected)

    def test_a_line_that_can_not_be_written_changes_no_answer_and_keeps_no_slot(self):
        gates = self.fill()
        self.limiter_emit.side_effect = RuntimeError("can't start new thread")

        def invalid():
            raise outcomes.InvalidError()

        def frees_a_slot():
            gates[0].release()
            heavy()
        self.assertEqual(load.within_capacity(self.request(), lambda: 'answered'), 'answered')
        for answer, error in ((invalid, outcomes.InvalidError), (frees_a_slot, outcomes.TooCostlyError)):
            with self.assertRaises(error):
                load.within_capacity(self.request(), answer)
        self.fill(1)
        self.assertFalse(self.gates[-1].refused)  # the slot it found was given back

    def test_a_quick_run_is_at_most_half_of_either_time_limit(self):
        self.configure(fhir={'quick_ms': 100000})
        gate = FhirGate(self.request()).acquire()
        self.gates.append(gate)
        for search, operation, expected in ((5000, 10000, 2500), (5000, 3000, 1500), (0, 10000, 0), (5000, -1, 0)):
            with self.subTest(search=search, operation=operation), override_settings(
                    FHIR_SEARCH_TIMEOUT_MS=search, FHIR_TX_TIME_LIMIT_MS=operation):
                self.assertEqual(gate.quick_ms, expected)

    def test_with_no_slots_at_all_the_quick_ones_are_answered(self):
        self.configure(fhir={'per_task': 0})
        self.assertEqual(load.within_capacity(self.request(), lambda: 'answered'), 'answered')
        self.assertIsInstance(self.run_heavy()[0], outcomes.BusyError)

    def test_its_own_error_is_its_answer(self):
        """However late: only too costly may be the quick time's doing"""
        self.fill()

        def invalid():
            time.sleep(0.045)
            raise outcomes.InvalidError()
        with self.assertRaises(outcomes.InvalidError):
            load.within_capacity(self.request(), invalid)

    def test_a_heavy_one_is_told_to_try_again(self):
        self.fill()
        error, seconds = self.run_heavy()
        self.assertIsInstance(error, outcomes.BusyError)
        self.assertLess(seconds, 0.1)
        status, outcome, headers = outcomes.outcome_for_exception(error)
        self.assertEqual((status, headers), (429, {'Retry-After': '5'}))
        self.assertEqual(outcome['issue'][0]['code'], 'throttled')
        self.assertIn('try again in 5 seconds', outcome['issue'][0]['details']['text'])
        line, = [line for line in self.lines() if line not in self.quick_runs()]
        self.assertEqual(
            {key: line[key] for key in ('decision', 'endpoint', 'tier', 'fhir_task_in_flight', 'fhir_task_limit')},
            {'decision': 'refused', 'endpoint': 'fhir $expand', 'tier': None, 'fhir_task_in_flight': 2,
             'fhir_task_limit': 2})

    def test_until_then_its_caller_is_told_so_at_once(self):
        gates = self.fill()
        self.run_heavy()
        with patch('core.fhir.load.quick_answer') as quick_answer:
            self.assertIsInstance(self.run_heavy()[0], outcomes.BusyError)
        quick_answer.assert_not_called()
        # another caller isn't, and nor is this one once a slot is free
        self.assertEqual(load.within_capacity(self.request(UserProfileFactory()), lambda: 'answered'), 'answered')
        gates[0].release()
        self.assertEqual(load.within_capacity(self.request(), lambda: 'answered'), 'answered')

    def test_while_a_task_is_busy_one_at_a_time_runs_without_a_slot(self):
        """However many callers there are. Until it is, nothing limits them"""
        self.fill()

        def another():
            return load.within_capacity(self.request(UserProfileFactory()), lambda: 'answered')
        self.assertEqual(load.within_capacity(self.request(), another), 'answered')  # not busy: both run
        self.run_heavy(UserProfileFactory())
        with self.assertRaises(outcomes.BusyError):
            load.within_capacity(self.request(), another)
        self.assertEqual([another(), another()], ['answered', 'answered'])  # each gives its turn back
        with override_settings(CAPACITY_TASK_ID='another-task'):
            self.fill()
            self.assertEqual(load.within_capacity(self.request(), another), 'answered')

    def test_the_wait_ends(self):
        self.fill()
        self.run_heavy()
        gate = FhirGate(self.request())
        for key in (gate.wait_key, gate.busy_key):
            self.assertTrue(0 < self.redis.ttl(key) <= 5)
            self.redis.delete(key)
        self.assertEqual(load.within_capacity(self.request(), lambda: 'answered'), 'answered')

    def test_a_heavy_one_runs_again_when_a_slot_came_free(self):
        """And its caller isn't told to wait"""
        gates, runs = self.fill(), []

        def answer():
            runs.append(load.DEADLINE.get())
            if len(runs) == 1:
                gates[0].release()
                heavy()
            return 'answered'
        self.assertEqual(load.within_capacity(self.request(), answer), 'answered')
        self.assertIsNotNone(runs[0])
        self.assertIsNone(runs[1])
        self.fill(1)
        self.assertEqual(load.within_capacity(self.request(), lambda: 'answered'), 'answered')

    def test_an_answer_after_the_quick_time_is_not_taken(self):
        """A batch answers the validations it had time for, and the rest as too costly"""
        self.fill()

        def late():
            time.sleep(0.06)
            return 'a part'
        with self.assertRaises(outcomes.BusyError):
            load.within_capacity(self.request(), late)

    def test_too_costly_the_time_may_have_caused_is_not_its_answer(self):
        self.fill()

        def index_timed_out():
            time.sleep(0.045)
            raise outcomes.TooCostlyError()
        with self.assertRaises(outcomes.BusyError):
            load.within_capacity(self.request(), index_timed_out)

    def test_a_turn_is_given_back_by_the_one_that_holds_it(self):
        self.fill()
        self.run_heavy(UserProfileFactory())
        first, second, third = (FhirGate(self.request(UserProfileFactory())).acquire() for _ in range(3))
        self.assertTrue(first.may_try())
        self.assertFalse(second.may_try())
        self.redis.delete(first.turn_key)  # it ran out
        self.assertTrue(second.may_try())
        first.end_try()
        self.assertFalse(third.may_try())
        self.redis.delete(second.busy_key)
        self.assertFalse(third.may_try())  # no longer busy, but one still runs
        second.end_try()
        self.assertTrue(third.may_try())

    def test_callers_who_are_not_signed_in_do_not_share_a_wait(self):
        self.fill()
        self.assertIsInstance(self.run_heavy(AnonymousUser())[0], outcomes.BusyError)
        self.assertEqual(load.within_capacity(self.request(AnonymousUser()), lambda: 'answered'), 'answered')

    def test_one_caller_does_not_keep_every_slot_while_another_waits(self):
        def acquire(user):
            self.gates.append(FhirGate(self.request(user)).acquire())
            return self.gates[-1]
        another, held = UserProfileFactory(), [acquire(self.user), acquire(self.user)]
        self.assertFalse(held[0].refused or held[1].refused)  # alone, it may have them all
        self.assertIsInstance(self.run_heavy(another)[0], outcomes.BusyError)
        held[0].release()
        refused = acquire(self.user)
        self.assertEqual((refused.refused, refused.scope), (True, 'fhir_user'))
        self.assertFalse(acquire(another).refused)
        held[1].release()
        self.assertFalse(acquire(self.user).refused)  # its one

    def test_a_kept_slot_is_kept_for_its_caller_s_own_time(self):
        """However it was refused, and whoever is refused after it"""
        self.fill()
        self.configure(fhir={'quick_ms': 0})
        first, later = UserProfileFactory(), UserProfileFactory()
        self.run_heavy(first)
        gate = FhirGate(self.request(first))
        until = self.redis.zscore(gate.waiting_key, first.id)
        self.assertTrue(15 < until - time.time() <= 20)
        self.assertGreater(self.redis.ttl(gate.waiting_key), 300)  # whatever the wait of the one refused last
        self.run_heavy(later)
        self.assertEqual(self.redis.zscore(gate.waiting_key, first.id), until)
        self.redis.zadd(gate.waiting_key, {first.id: time.time() - 1})
        self.assertEqual(gate.acquire().limits['fhir_user'], 1)  # for the later one
        self.assertEqual(FhirGate(self.request(later)).acquire().limits['fhir_user'], 2)

    def test_callers_who_are_not_signed_in_count_as_one_for_the_slots(self):
        held = [FhirGate(self.request(AnonymousUser())).acquire() for _ in range(2)]
        self.gates += held
        self.run_heavy()
        held[0].release()
        self.assertTrue(FhirGate(self.request(AnonymousUser())).acquire().refused)
        self.assertEqual(load.within_capacity(self.request(), lambda: 'answered'), 'answered')

    def test_with_no_quick_time_none_runs_without_a_slot(self):
        self.fill()
        self.configure(fhir={'quick_ms': 0})
        answer = Mock()
        with self.assertRaises(outcomes.BusyError):
            load.within_capacity(self.request(), answer)
        answer.assert_not_called()

    def test_staff_and_tiers_change_nothing(self):
        self.fill()
        self.user.is_staff = True
        self.assertIsInstance(self.run_heavy()[0], outcomes.BusyError)

    def test_shadow_and_off_refuse_nothing(self):
        for mode in ('shadow', 'off'):
            with self.subTest(mode=mode):
                self.fill()
                self.configure(fhir={'mode': mode})
                self.assertIsInstance(self.run_heavy()[0], outcomes.TooCostlyError)
        self.assertEqual([line['decision'] for line in self.lines()], ['shadow-refused'])

    def test_without_redis_nothing_is_refused(self):
        self.fill()
        with patch.object(RedisLanes, 'run_script', side_effect=redis.ConnectionError('down')):
            self.assertIsInstance(self.run_heavy()[0], outcomes.TooCostlyError)


@override_settings(CAPACITY_TASK_ID='task-a', FHIR_SEARCH_TIMEOUT_MS=5000, FHIR_TX_TIME_LIMIT_MS=10000)
class FhirLoadViewsTest(FhirLoadTestMixin, OCLAPITestCase):
    def test_a_second_run_has_its_own_resolver(self):
        gates, resolvers = self.fill(), []

        def search(view):
            resolvers.append(view.get_fhir_resolver())
            if len(resolvers) == 1:
                gates[0].release()
                heavy()
            return {}
        with patch('core.fhir.mixins.search_bundle', search):
            self.client.get('/fhir/CodeSystem/', HTTP_AUTHORIZATION=f'Token {self.user.get_token()}')
        self.assertEqual(len({id(resolver) for resolver in resolvers}), 2)

    def test_an_operation_and_a_search_answer_an_outcome_and_when_to_try_again(self):
        self.fill()
        for path, runs in (('/fhir/ValueSet/$expand?url=http://x.org/vs', 'core.value_sets.views.ValueSetExpandView'
                                                                         '.get_fhir_parameters'),
                           ('/fhir/CodeSystem/', 'core.fhir.mixins.search_bundle'),
                           ('/fhir/metadata?mode=terminology', 'core.fhir.capabilities.code_systems')):
            with self.subTest(path=path), patch(runs, side_effect=lambda *_: heavy()):
                response = self.client.get(path, HTTP_AUTHORIZATION=f'Token {UserProfileFactory().get_token()}')
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.headers['Retry-After'], '5')
                self.assertEqual(response.json()['resourceType'], 'OperationOutcome')

    def test_a_batch_cut_short_is_not_an_answer(self):
        """In the quick time it answers what it had no time for as too costly, and with a slot all of it"""
        entry = {'name': 'validation', 'resource': {'resourceType': 'Parameters', 'parameter': [
            {'name': 'url', 'valueUri': 'http://x.org/cs'}, {'name': 'code', 'valueCode': 'a'}]}}
        gates, codes = self.fill(), []

        def slow(*_):
            time.sleep(0.03)
            codes.append(1)
            if len(codes) == 2:
                gates[0].release()
            return {'parameters': []}
        with patch('core.fhir.ops.batch_validate.validate_code_system', slow):
            response = self.client.post(
                '/fhir/CodeSystem/$batch-validate-code', {'resourceType': 'Parameters', 'parameter': [entry] * 4},
                format='json', HTTP_AUTHORIZATION=f'Token {self.user.get_token()}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(codes), 2 + 4)
        self.assertNotIn('too-costly', response.content.decode())
