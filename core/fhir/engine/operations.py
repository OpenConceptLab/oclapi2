"""
Where the FHIR operations meet the engine: whether a request is the engine's, and running an engine operation for
it with the request's resources, inputs, limits and stored content.

- Which requests are the engine's: takes(), the one rule for every operation, set out in core.fhir.engine's docstring.
- An engine operation that finds its value set is a stored one (a StoredRepository: the url names a value set OCL
  stores and the request carries none with that url) hands back to the stored path, which answers the request as it
  would without the tx-resources.
- Its failures are OperationOutcomes with the IG's issue types and message ids (EngineError), never a 5xx.
- $expand (run_expand) answers a ValueSet, R5-shaped ({'engine_value_set': ...}), that core.fhir.adapters.r4 writes as
  R4. It returns at most FHIR_TX_EXPANSION_LIMIT codes, or fewer when the request's X-TOO-COSTLY-THRESHOLD header asks
  for a lower limit (a header can't raise it).
"""
import re
import time
from contextvars import ContextVar

import core.fhir.stored  # pylint: disable=unused-import  # installs the stored provider
from core.collections.evaluation import STATEMENT_TIMEOUT_MARGIN
from core.fhir import outcomes
from core.fhir.engine import expand, messages
from core.fhir.engine.context import (
    BUILD_LIMIT_FACTOR, StoredContent, StoredRepository, TxContext, limits, marked_global)
from core.fhir.engine.outcome import Issue
from core.fhir.engine.params import ParameterError, TxParameters
from core.fhir.engine.resources import RequestResources, ResourceError, TooManyResources, is_absolute_url
from core.fhir.load import deadline_in
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import UnresolvedError
from core.fhir.search import within_search_timeout
from core.fhir.workspace.workspace import workspace_on

RESOURCE_INPUTS = ('valueSet', 'codeSystem')


def applies(parameters):
    """Whether the request carries terminology resources for the engine."""
    return 'tx-resource' in parameters or any(isinstance(parameters.get(name), dict) for name in RESOURCE_INPUTS)


def canonical(url):
    """A canonical without its |version; None for anything that isn't a non-empty text."""
    return url.partition('|')[0] or None if isinstance(url, str) else None


def carried_resources(parameters):
    """The terminology resources the request carries, read as given (nothing is checked here): each tx-resource and
    inline valueSet or codeSystem, and the resources they contain."""
    stack = carried_at_top(parameters)
    while stack:
        resource = stack.pop()
        if isinstance(resource, dict):
            yield resource
            contained = resource.get('contained')
            stack.extend(contained if isinstance(contained, list) else [])


def coding_system(value):
    """A Coding input's system as given: a dict's, or a GET token's (system|code, as core.fhir.parameters reads it)."""
    if isinstance(value, str):
        return value.partition('|')[0] if '|' in value else None
    return value.get('system') if isinstance(value, dict) else None


def coding_systems(parameters):
    """The code systems a request's system, coding or codeableConcept names, as given (a malformed one is left for
    the operation's own input checks to report)."""
    concept = parameters.get('codeableConcept')
    codings = concept.get('coding') if isinstance(concept, dict) else None
    return [parameters.get('system')] + [
        coding_system(coding) for coding in [parameters.get('coding'), *(codings if isinstance(codings, list) else [])]]


def ocl_stores(resolver, resource_type, url):
    """Whether OCL stores a resource_type at url (any version) that the resolver's caller may see."""
    try:
        resolver.resolve(resource_type, url)
    except UnresolvedError:
        return False
    return True


def takes(parameters, resolver, resource_type, targets, inline=None):
    """
    Whether the engine answers this request, by the rule core.fhir.engine's docstring sets out. `targets`: the
    canonicals of the resource_type the operation is about, as the request names them; `inline`: the input holding an
    inline target (valueSet, codeSystem).
    """
    if not applies(parameters):
        return False
    if inline and isinstance(parameters.get(inline), dict):
        return True
    urls = {canonical(target) for target in targets} - {None}
    if not urls:
        return True  # nothing named: the engine says what's missing, as the IG words it
    if urls & {canonical(resource.get('url')) for resource in top_level(parameters, resource_type)}:
        return True  # (its versions are the engine's to resolve: it hands back to the stored path when they pick one)
    deadline = deadline_from(time.monotonic(), limits()['time_limit_ms'])
    for url in urls:
        if time.monotonic() > deadline:
            raise outcomes.TooCostlyError(messages.text('too_slow'), tx_issue_type='too-costly')
        if not ocl_stores(resolver, resource_type, url):
            return True
    return False


SUPPLEMENTS_ON_STORED = ("Code system supplements aren't supported yet for content OCL stores: send the request "
                         "without them (a global supplement in tx-resource, or useSupplement).")


def refuse_supplements_on_stored(parameters):
    """
    Before the stored path answers (a target OCL stores, at the type or the instance level): a supplement the request
    carries globally (codesystem-supplement-global) or names (useSupplement) is refused as not supported, since the
    stored path reads none and would ignore it. One about another code system is refused too: never ignored.
    """
    named = 'useSupplement' in parameters
    if named or any(map(global_supplement, carried_resources(parameters))):
        raise outcomes.NotSupportedError(SUPPLEMENTS_ON_STORED, expression='useSupplement' if named else 'tx-resource',
                                         tx_issue_type='not-supported', status_code=422)


def carried_at_top(parameters):
    """What the request carries at the top: each tx-resource and inline valueSet or codeSystem, as given."""
    return [value for key, value in parameters.items if key == 'tx-resource' or key in RESOURCE_INPUTS]


def top_level(parameters, resource_type):
    """The resources of resource_type the request carries at the top: the ones the engine resolves a canonical to (a
    contained one only resolves within its container)."""
    return [value for value in carried_at_top(parameters)
            if isinstance(value, dict) and value.get('resourceType') == resource_type]


def global_supplement(resource):
    """Whether the resource, as given, is a global supplement (codesystem-supplement-global)."""
    return resource.get('content') == 'supplement' and marked_global(resource)


def takes_codeable_concept(parameters, resource_type):
    """
    Whether the engine answers a CodeableConcept of several codings on stored content, which the stored path refuses:
    when the stored value set provider (ValueSet) or stored code-system provider (CodeSystem) is installed, so that
    the several-coding rules stay the engine's (core.fhir.engine.validate). Not when the url or a coding names its
    target by an OCL path, which only the stored path reads; nor while FHIR_WORKSPACE_TOGGLE is absent or off, which
    turns off all the engine answers.
    """
    concept = parameters.get('codeableConcept')
    codings = concept.get('coding') if isinstance(concept, dict) else None
    if not isinstance(codings, list) or len(codings) < 2:
        return False
    named = [parameters.get('url')] + [coding.get('system') for coding in codings if isinstance(coding, dict)]
    if any(isinstance(name, str) and name and not is_absolute_url(name) for name in named):
        return False
    hook = StoredContent.value_set_provider if resource_type == 'ValueSet' else StoredContent.code_system_provider
    return hook is not None and workspace_on()


class EngineError(outcomes.FhirError):
    """An engine Issue that answers the request: its OperationOutcome (with any issues it carries), its status."""

    def __init__(self, issue):
        super().__init__(issue.message, status_code=issue.status if 400 <= issue.status < 600 else 422)
        self.issue = issue

    def outcome(self):
        issues = [self.issue.as_dict()]
        issues += [extra.as_dict() for extra in self.issue.extra]
        return outcomes.operation_outcome(*issues)


THRESHOLD_HEADER = 'X-TOO-COSTLY-THRESHOLD'
THRESHOLD = re.compile('0*([0-9]{1,9})')


def expansion_limit(parameters, limit):
    """The most codes an expansion may return: the server's limit, or a lower one X-TOO-COSTLY-THRESHOLD asks for (a
    positive whole number; one of more than 9 digits is above any limit, and anything else is ignored)."""
    threshold = str((getattr(parameters, 'headers', None) or {}).get(THRESHOLD_HEADER) or '').strip()
    whole = THRESHOLD.fullmatch(threshold)
    asked = int(whole[1]) if whole else 0
    return min(asked, limit) if asked else limit


# The deadline of the batch an operation runs in ($batch-validate-code), which bounds each entry's own
BATCH_DEADLINE = ContextVar('fhir_tx_batch_deadline', default=None)
# What the batch's validations read once for all of them (StoredContent.cache): they're one caller's, at one base
BATCH_STORED = ContextVar('fhir_tx_batch_stored', default=None)


def deadline_from(start, time_limit_ms):
    """A request's deadline: its time limit from when it started, and never past its batch's."""
    own = deadline_in(time_limit_ms, start)
    batch = BATCH_DEADLINE.get()
    return own if batch is None else min(own, batch)


def context_for(parameters, resolver, validating=True):
    """
    The request's TxContext: its resources (within the limits), its inputs (as $validate-code reads them, or with
    validating False as $expand does), and the stored content behind them.
    """
    start = time.monotonic()  # reading the request's resources counts towards its time
    settings = limits()
    deadline = deadline_from(start, settings['time_limit_ms'])

    def check_time():
        if time.monotonic() > deadline:
            raise messages.issue('error', 'too-costly', 'too-costly', 'too_slow')
    try:
        resources = RequestResources.from_parameters(
            parameters, settings['resource_limit'], settings['concept_limit'], check_time)
        params = TxParameters(parameters, validating)
    except ResourceError as ex:  # at the element when known (core.fhir.engine.resources.check_resource)
        raise outcomes.InvalidError(str(ex), expression=ex.expression or 'tx-resource') from ex
    except TooManyResources as ex:
        raise outcomes.TooCostlyError(str(ex), tx_issue_type='too-costly') from ex
    except ParameterError as ex:
        raise outcomes.InvalidError(str(ex), expression=ex.name) from ex
    except Issue as issue:
        raise EngineError(issue) from issue
    return TxContext(
        resources, params, StoredContent(resolver, BATCH_STORED.get()), settings['time_limit_ms'],
        expansion_limit(parameters, settings['expansion_limit']),
        settings['expansion_limit'] * BUILD_LIMIT_FACTOR, deadline=deadline)


def for_stored_path(parameters, stored, name):
    """
    The inputs for the stored path answering a StoredRepository: with the version the engine's version rules chose
    (default-valueset-version, force-system-version...) as `name` (valueSetVersion, version) in place of any the
    request named (as `name`, or as url|version), when they differ.
    """
    version = stored.version_named
    base, _, piped = str(parameters.get('url') or '').partition('|')
    if not version or version == (parameters.get(name) or piped or None):
        return parameters
    items = [(key, base if key == 'url' and piped else value) for key, value in parameters.items if key != name]
    return FhirParameters(items + [(name, version)], parameters.headers)


def answer_of(operation, parameters, context):
    """The operation's answer for the context; its failures as the errors core.fhir answers."""
    try:
        return operation(parameters, context)
    except Issue as issue:
        raise EngineError(issue) from issue
    except ParameterError as ex:
        raise outcomes.InvalidError(str(ex), expression=ex.name) from ex


def timed_answer(operation, parameters, context):
    """answer_of, each database query it runs bounded by the time the request has left (its deadline), the timeout set
    again only once that has dropped by the evaluation's margin (STATEMENT_TIMEOUT_MARGIN): a query the database
    cancels makes it too costly."""
    return within_search_timeout(lambda: answer_of(operation, parameters, context), messages.text('too_slow'),
                                 deadline=context.deadline, margin=STATEMENT_TIMEOUT_MARGIN,
                                 parallel_hash=False)  # as stored $expand's are


WORKSPACE_OFF = ("This server doesn't evaluate terminology resources carried in a request now (tx-resource, or an "
                 "inline valueSet or codeSystem): send the request without them, about content OCL stores.")


def refuse_when_off(parameters):
    """A request that carries terminology resources is answered not-supported while OCL's FHIR_WORKSPACE_TOGGLE is
    absent or off (core.fhir.workspace): the switch that turns their evaluation off."""
    if applies(parameters) and not workspace_on():
        raise outcomes.NotSupportedError(WORKSPACE_OFF, expression='tx-resource', tx_issue_type='not-supported',
                                         status_code=422)


def run(operation, parameters, resolver):
    """
    The engine's answer to the operation: its output parameters as a Parameters resource ({'parameters': ...}), or
    the StoredRepository the stored path is to answer for. Refused while carried content isn't evaluated
    (refuse_when_off).
    """
    refuse_when_off(parameters)
    answer = timed_answer(operation, parameters, context_for(parameters, resolver))
    if isinstance(answer, StoredRepository):
        return answer
    return {'parameters': answer}


def run_expand(parameters, resolver):
    """
    The engine's $expand: the expanded ValueSet, R5-shaped ({'engine_value_set': ...}), or the StoredRepository the
    stored path is to answer for. Refused while carried content isn't evaluated (refuse_when_off).
    """
    refuse_when_off(parameters)
    answer = timed_answer(expand.expand, parameters, context_for(parameters, resolver, validating=False))
    if isinstance(answer, StoredRepository):
        return answer
    return {'engine_value_set': answer}
