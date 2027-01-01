"""
How FHIR's operations and searches share the server: only a few heavy ones run at once on each API task, so they leave
workers to the rest of the API (OpenConceptLab/ocl_online#1009). It depends on load only, and is the same for every
caller. It counts only them: not a read of one resource, and not a heavy `$match`, whose own lanes don't count these
either, so the two can fill a task together.

- A request takes one of its task's slots (the FHIR lane of the capacity limiter, core.capacity.limiter.FhirGate) and
  runs with its full time limit.
- What a request costs isn't known before it runs. So with every slot taken, it runs all the same, for `quick_ms` at
  most: most are answered well within it. One that isn't takes a slot, if one is free by then, and runs again with its
  full time; else it's a 429 that says when to try again (outcomes.BusyError).
- Until then, when no slot is free: that caller's requests are answered so at once, and of the others' only one at a
  time gets its quick run on that task. Before a task's first such answer nothing limits the quick runs: for `quick_ms`,
  every worker can be in one.
- A caller may have every slot, but one less while another waits for one (FhirGate.get_lanes). With one slot in all,
  the default, there's none to keep for who waits: it goes to whoever asks first once it's free.
- So `per_task` counts slots, not workers: a quick run has a worker and no slot, and so has an answer being written.

within_capacity() bounds the quick run by a deadline (DEADLINE) that every time limit of FHIR's reads
(deadline_in): a limit ends when it would, or at that deadline if it's earlier.
"""
import time
from contextvars import ContextVar

from core.capacity.constants import QUICK_RUN_ANSWERED
from core.capacity.limiter import FhirGate
from core.fhir import outcomes

DEADLINE = ContextVar('fhir_deadline', default=None)  # a time.monotonic(), None for no other than each limit's own


def deadline_in(milliseconds, start):
    """The deadline (a time.monotonic()) of a time limit that starts at `start`."""
    own, bound = start + milliseconds / 1000, DEADLINE.get()
    return own if bound is None else min(own, bound)


def is_too_costly(error):
    return error.outcome()['issue'][0]['code'] == 'too-costly'


def quick_answer(answer, milliseconds):
    """
    (whether answer() was done within the time, its answer). An answer that came later may be missing what there was
    no time for (a batch's last validations), so it isn't one; nor is too costly in the last fifth of the time: a
    search index gets a little less than what's left (core.fhir.mapping_index). Any other error is the answer.
    """
    started = time.monotonic()
    token = DEADLINE.set(started + milliseconds / 1000)
    try:
        result = answer()
    except outcomes.FhirError as error:
        if time.monotonic() < started + 0.8 * milliseconds / 1000 or not is_too_costly(error):
            raise
        return False, None
    finally:
        DEADLINE.reset(token)
    return time.monotonic() < started + milliseconds / 1000, result


def within_capacity(request, answer):
    """answer(), which only reads, as the FHIR lane lets it run: it may be called twice."""
    gate = FhirGate(request).acquire()
    tried = gate.refused and gate.quick_ms > 0 and gate.may_try()
    if tried:
        started, done = time.monotonic(), True  # (an error it raises is its answer)
        try:
            done, result = quick_answer(answer, gate.quick_ms)
        finally:
            milliseconds = int((time.monotonic() - started) * 1000)
            gate.end_try()
            if done:
                gate.log_quick_run(QUICK_RUN_ANSWERED, milliseconds)
        if done:
            return result
        first, gate = gate, FhirGate(request).acquire()
        first.log_quick_run(gate.quick_run_result, milliseconds)  # with the limits it ran under
    try:
        if gate.refused:
            if tried:
                gate.tell_to_wait()
            gate.keep_a_slot()
            raise outcomes.BusyError(gate.retry_after)
        return answer()
    finally:
        gate.release()  # its slot, if it has one; and it logs a refusal
