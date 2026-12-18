"""
The workspace (core.fhir.workspace) opened for one request the request-scoped engine answers, and its failures as the
answers core.fhir gives.

    with request_workspace(context, parameters, resolver) as workspace:
        expansion = workspace.expand(value_set)
        ...  # rendering reads the workspace's rows, so it happens here too

- It holds the request's carried resources (context.resources), its resolver, the version parameters it names
  (system-version, force-system-version, check-system-version, default-valueset-version), the supplements it names
  (useSupplement) and the time it has left (context.deadline), and stays open while the caller evaluates and renders.
  While open, it's context.workspace.
- Its failures: turned off (WorkspaceOff), something it can't evaluate (WorkspaceUnsupported) or no evaluation opening
  now (EvaluationUnavailable) is not-supported (422); out of time (EvaluationTooCostly) is too-costly; a value set that
  imports itself (WorkspaceInvalid) is vs-invalid, as the engine words it (VALUESET_CIRCULAR_REFERENCE).
"""
import time
from contextlib import contextmanager

from core.collections.evaluation import EvaluationTooCostly, EvaluationUnavailable
from core.fhir import outcomes
from core.fhir.engine import messages
from core.fhir.workspace.workspace import VERSION_PARAMETERS, Workspace, WorkspaceInvalid, WorkspaceOff, \
    WorkspaceUnsupported


def version_parameters(parameters):
    """The version parameters a request names ({name: [url|version, ...]}), each as given."""
    return {name: [value for value in parameters.getlist(name) if isinstance(value, str) and value]
            for name in VERSION_PARAMETERS}


def time_left(context):
    """The seconds the request has left by its deadline (none, once it's passed)."""
    return max(context.deadline - time.monotonic(), 0)


@contextmanager
def request_workspace(context, parameters, resolver):
    """The request's Workspace, open (and context.workspace) while the caller uses it; its failures as FHIR answers."""
    workspace = Workspace(context.resources, resolver, seconds=time_left(context),
                          parameters=version_parameters(parameters), supplements=context.params.use_supplements)
    try:
        with workspace.open():
            context.workspace = workspace
            yield workspace
    except (WorkspaceOff, WorkspaceUnsupported, EvaluationUnavailable) as error:
        raise outcomes.NotSupportedError(str(error) or None, tx_issue_type='not-supported', status_code=422) from error
    except EvaluationTooCostly as error:
        raise messages.issue('error', 'too-costly', 'too-costly', 'too_slow') from error
    except WorkspaceInvalid as error:
        raise messages.issue('error', 'processing', 'vs-invalid', 'VALUESET_CIRCULAR_REFERENCE',
                             value_set=error.value_set or '') from error
    finally:
        context.workspace = None
