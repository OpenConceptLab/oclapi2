"""
How FHIR's operations and searches share the server: only a few heavy ones run at once on each API task, so the rest of
the API keeps workers free (OpenConceptLab/ocl_online#1009). It depends on load only, and is the same for every caller.

- A request takes one of its task's slots (the FHIR lane of the capacity limiter, core.capacity.limiter.FhirGate) and
  runs with its full time limit.
- What a request costs isn't known before it runs. So with every slot taken, it runs all the same, for `quick_ms` at
  most: most are answered well within it. One that isn't takes a slot, if one is free by then, and runs again with its
  full time; else it's a 429 that says when to try again (outcomes.BusyError).
- Until then, when no slot is free: that caller's requests are answered so at once, and of the others' only one at a
  time gets its quick run on that task. So however many heavy ones come, a worker stays free for the rest of the API.

within_capacity() bounds the quick run by a deadline (by_deadline) that every time limit of FHIR's reads
(deadline_in): a limit ends when it would, or at that deadline if it's earlier.
"""
import time
from contextlib import contextmanager
from contextvars import ContextVar

from core.capacity.limiter import FhirGate
from core.fhir import outcomes

DEADLINE = ContextVar('fhir_deadline', default=None)  # a time.monotonic(), None for no other than each limit's own


def deadline_in(milliseconds, start=None):
    """The deadline (a time.monotonic()) of a time limit that starts now, or at `start`."""
    own = (time.monotonic() if start is None else start) + milliseconds / 1000
    bound = DEADLINE.get()
    return own if bound is None else min(own, bound)


@contextmanager
def by_deadline(deadline):
    token = DEADLINE.set(deadline)
    try:
        yield
    finally:
        DEADLINE.reset(token)


def quick_answer(answer, milliseconds):
    """
    (whether answer() was done within the time, its answer). An answer that came later may be missing what there was
    no time for (a batch's last validations), so it isn't one; nor is an error in the last fifth of the time, which the
    time may have caused: a search index gets a little less than what's left (core.fhir.mapping_index).
    """
    started = time.monotonic()
    try:
        with by_deadline(started + milliseconds / 1000):
            result = answer()
    except outcomes.FhirError:
        if time.monotonic() < started + 0.8 * milliseconds / 1000:
            raise
        return False, None
    return time.monotonic() < started + milliseconds / 1000, result


def within_capacity(request, answer):
    """answer(), which only reads, as the FHIR lane lets it run: it may be called twice."""
    gate = FhirGate(request).acquire()
    tried = gate.refused and gate.may_try()
    if tried:
        try:
            done, result = quick_answer(answer, gate.quick_ms)
        finally:
            gate.end_try()
        if done:
            return result
        gate = FhirGate(request).acquire()
    try:
        if gate.refused:
            if tried:
                gate.tell_to_wait()
            raise outcomes.BusyError(gate.retry_after)
        return answer()
    finally:
        gate.release()  # its slot, if it has one; and it logs a refusal
