"""
ValueSet and CodeSystem $batch-validate-code (the HL7 Terminology Ecosystem IG's batch validation): one request,
many $validate-code validations, each a `validation` parameter holding a Parameters resource.

- Every input given at the top level (url, the resources carried, version rules, lenient-display-validation,
  displayLanguage...) applies to every validation, as the IG has it; one an entry gives itself overrides the top-level
  one for that entry, but tx-resource always applies.
- Each entry is answered as that type's $validate-code answers it (core.fhir.ops.validate_code, so the request-scoped
  engine when the entry carries terminology resources, the stored path otherwise): on ValueSet, an entry with neither
  url nor valueSet validates its code in its own code system, as ValueSet/$validate-code does.
- The answer has one `validation` per entry, in order: its Parameters, or the OperationOutcome of a validation that
  couldn't be performed. One bad entry never fails the batch.
- Bounds: at most FHIR_TX_BATCH_LIMIT entries, and the terminology resources of the whole batch within the engine's
  limits (more is a 422 too-costly); FHIR_TX_TIME_LIMIT_MS for the whole batch, every entry's work included: an entry
  reached or running past it is answered too-costly, the others stand. An entry answered by the stored path is bounded
  by that path's own cost (a fixed number of queries) rather than the engine's deadline.
"""
import time

from django.conf import settings

from core.fhir import outcomes
from core.fhir.engine.operations import BATCH_DEADLINE, BATCH_STORED
from core.fhir.engine.resources import ResourceError, TooManyResources, carried, check_limits, concept_count
from core.fhir.ops.validate_code import validate_code_system, validate_value_set
from core.fhir.parameters import FhirParameters

TOO_LATE = 'The batch took too long: this validation was not performed.'


def entry_parameters(entry, shared, headers):
    """One entry's inputs: the shared ones it doesn't give itself (tx-resource always), then its own."""
    items = entry.get('parameter', []) if isinstance(entry, dict) else None
    if not isinstance(entry, dict) or entry.get('resourceType') != 'Parameters' or not isinstance(items, list) or \
            not all(isinstance(item, dict) and isinstance(item.get('name'), str) for item in items):
        raise outcomes.InvalidError('Each validation must be a Parameters resource.', expression='validation')
    try:
        own = FhirParameters.from_resource(entry).items
    except (AttributeError, TypeError) as ex:  # a part that isn't a parameter, at any depth
        raise outcomes.InvalidError('Each validation must be a Parameters resource.', expression='validation') from ex
    given = {name for name, _ in own}
    return FhirParameters(
        [(name, value) for name, value in shared if name == 'tx-resource' or name not in given] + own, headers)


def readable(resources):
    """
    Those of a request's or an entry's resources the limits can count: [] for a set one of whose resources can't be
    read or is nested too deep, as the entry that carries them is answered with its own error.
    """
    try:
        for resource in resources:
            concept_count(resource.get('concept'), settings.FHIR_TX_CONCEPT_LIMIT)
        return resources
    except ResourceError:
        return []


def check_batch_resources(parameters, entries, deadline):
    """
    The terminology resources the whole batch carries (the shared ones once, then each entry's) within the limits; a
    malformed entry is left to its own answer, and the others still count. False when the deadline passes first: each
    entry is then answered too-costly.
    """
    try:
        resources = readable(carried(parameters))
    except (ResourceError, outcomes.FhirError):
        resources = []
    for entry in entries:
        if time.monotonic() > deadline:
            return False
        try:
            resources += readable(carried(entry_parameters(entry, [], {})))
        except (ResourceError, outcomes.FhirError):
            continue
    if time.monotonic() > deadline:
        return False
    try:
        check_limits(resources, settings.FHIR_TX_RESOURCE_LIMIT, settings.FHIR_TX_CONCEPT_LIMIT)
    except TooManyResources as ex:
        raise outcomes.TooCostlyError(str(ex), tx_issue_type='too-costly') from ex
    return True


def batch(parameters, resolver, code_system):
    """The version-neutral answer: {'validations': [each entry's $validate-code answer, or an OperationOutcome]}."""
    entries = parameters.getlist('validation')
    if len(entries) > settings.FHIR_TX_BATCH_LIMIT:
        raise outcomes.TooCostlyError(
            f'The batch has {len(entries)} validations; at most {settings.FHIR_TX_BATCH_LIMIT} are processed.',
            tx_issue_type='too-costly')
    deadline = time.monotonic() + settings.FHIR_TX_TIME_LIMIT_MS / 1000  # counting the resources counts too
    if not check_batch_resources(parameters, entries, deadline):
        too_late = outcomes.outcome_for_exception(outcomes.TooCostlyError(TOO_LATE, tx_issue_type='too-costly'))[1]
        return {'validations': [{'outcome': too_late} for _ in entries]}
    shared = [(name, value) for name, value in parameters.items if name != 'validation']
    token, stored_token = BATCH_DEADLINE.set(deadline), BATCH_STORED.set({})
    try:
        return {'validations': [validated(entry, shared, parameters.headers, resolver, code_system, deadline)
                                for entry in entries]}
    finally:
        BATCH_DEADLINE.reset(token)
        BATCH_STORED.reset(stored_token)


def validated(entry, shared, headers, resolver, code_system, deadline):  # pylint: disable=too-many-arguments
    """One entry's answer ({'answer': ...}), or its OperationOutcome ({'outcome': ...})."""
    try:
        if time.monotonic() > deadline:
            raise outcomes.TooCostlyError(TOO_LATE, tx_issue_type='too-costly')
        inputs = entry_parameters(entry, shared, headers)
        validate = validate_code_system if code_system else validate_value_set
        return {'answer': validate(inputs, resolver)}
    except Exception as ex:  # pylint: disable=broad-exception-caught
        return {'outcome': outcomes.outcome_for_exception(ex)[1]}


def value_set_batch(parameters, resolver, instance_id=None):  # pylint: disable=unused-argument
    return batch(parameters, resolver, code_system=False)


def code_system_batch(parameters, resolver, instance_id=None):  # pylint: disable=unused-argument
    return batch(parameters, resolver, code_system=True)
