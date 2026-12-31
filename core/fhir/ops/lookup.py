"""
CodeSystem $lookup (SVCM ITI-98, FHIR R4's $lookup), version-neutral: what OCL holds about a code of the code system
version the request names. core.fhir.adapters.r4 writes the answer as R4 Parameters.

- The code system: `system` and `version` (or a `coding`'s), resolved by core.fhir.resolve at the base's namespace: a
  released version, the newest the caller is shown unless one is named (HEAD only when named); public only at /fhir/;
  at an owner base, private ones to those who may view them. CodeSystem/{id}/$lookup names it as a read does. One the
  caller isn't shown answers exactly as one that doesn't exist.
- The code: that version's concept, retired ones too, which are flagged inactive (core.fhir.ops.concepts).
- The answer: name, version (the one resolved), display, code (as asked), system, and what `property` asks for. With
  none asked for, as ever: abstract (OCL has no abstract concepts), each of the concept's names as a designation (its
  language, and its OCL name type as use), and the inactive property. With `property`, those named among abstract,
  definition, designation and the properties its code system declares (core.fhir.properties: its own, conceptclass,
  datatype, inactive and status), and parent and child, the hierarchy as the API's $cascade reads it
  (core.fhir.hierarchy), each with its display; `*` asks for all of them, and lang.X for the designations in
  language X. A name it doesn't know is ignored, as the IG's tests have it. `definition` is the concept's
  definition, in the display language, else its code system's, else the default locale, else any.
  `displayLanguage` picks the display among the concept's names in that language; a concept without names is
  displayed by its code.
- Errors: no code, or no system at the type level, is a 400; a code system that doesn't resolve is a 422
  not-found, a code it doesn't hold a 404 (tx-issue-type invalid-code).
- Cost: a fixed number of queries whatever the size of the code system: resolution, the concept, its names, and as
  asked for, its descriptions, and its parents and children ($cascade's step, a probe and two queries each; more than
  FHIR_LOOKUP_RELATED_LIMIT of either is too costly, a 422), all within FHIR_TX_TIME_LIMIT_MS.
- A type-level request that carries terminology resources (tx-resource) is the request-scoped engine's
  (core.fhir.engine.lookup), which hands back to this path a code system OCL stores that it has no provider for.
"""
import time

from django.conf import settings
from rest_framework import status

from core.common.fhir_helpers import language_key

from core.fhir import outcomes
from core.fhir.constants import LOOKUP_TOO_COSTLY, PROPERTIES_TOO_COSTLY
from core.fhir.engine import lookup as engine_lookup, operations as engine
from core.fhir.engine.context import StoredRepository
from core.fhir.hierarchy import related
from core.fhir.ops.concepts import (
    coded_input, find_concept, display_of, designations, fhir_code, instance_version, mismatch, system_of)
from core.fhir.properties import definition_of, property_values
from core.fhir.resolve import UnresolvedError
from core.fhir.search import within_search_timeout

ALL_PROPERTIES = '*'
LANGUAGE_PREFIX = 'lang.'  # lang.X asks for the designations in language X


def code_system_version(coding, resolver, instance_id=None):
    """The code system version a $lookup or $validate-code names: the instance, else the coding's system and version."""
    if instance_id:
        return instance_version('CodeSystem', instance_id, coding.version, resolver)
    return resolver.resolve('CodeSystem', coding.system, coding.version)


def designations_asked(concept, wanted):
    """Its designations: all of them with designation or * (or no property asked for), else those in the languages
    lang.X asks for (either spelling, any case)."""
    if wanted is None or {'designation', ALL_PROPERTIES} & wanted:
        return designations(concept)
    languages = {language_key(name[len(LANGUAGE_PREFIX):]) for name in wanted if name.startswith(LANGUAGE_PREFIX)}
    return [item for item in designations(concept) if language_key(item['language']) in languages]


def lookup(parameters, resolver, instance_id=None):
    """$lookup for the resolver's base and caller, optionally on an instance; the engine's for a request that carries
    terminology resources, unless it hands the request back."""
    if not instance_id and engine.takes(parameters, resolver, 'CodeSystem', engine.coding_systems(parameters)):
        engine_answer = engine.run(engine_lookup.lookup, parameters, resolver)
        if not isinstance(engine_answer, StoredRepository):
            return engine_answer
    engine.refuse_supplements_on_stored(parameters)
    return within_search_timeout(
        lambda: stored_lookup(parameters, resolver, instance_id),
        PROPERTIES_TOO_COSTLY if parameters.texts('property') else LOOKUP_TOO_COSTLY,
        deadline=engine.deadline_from(time.monotonic(), settings.FHIR_TX_TIME_LIMIT_MS))


def stored_lookup(parameters, resolver, instance_id):  # pylint: disable=too-many-locals
    coding = coded_input(parameters, 'system', 'version')
    target = coding._replace(version=parameters.text('version') or coding.version)
    code = coding.require('code', '$lookup needs the code to look up.')
    if not instance_id:
        coding.require('system', '$lookup needs the system the code is from.')
    try:
        version = code_system_version(target, resolver, instance_id)
    except UnresolvedError as ex:
        raise outcomes.NotFoundError(
            str(ex.detail), tx_issue_type='not-found', status_code=status.HTTP_422_UNPROCESSABLE_ENTITY) from ex
    conflict = mismatch(parameters, coding, version, 'system', instance_id)
    if conflict:
        raise outcomes.InvalidError(f'{conflict[1]}: this $lookup is on {instance_id}.', expression=conflict[0])
    system = system_of(version, coding.system)
    concept = find_concept(version, code)
    if not concept:
        raise outcomes.NotFoundError(
            f"Unable to find code '{code}' in {system} version {version.version}", tx_issue_type='invalid-code')
    wanted = set(parameters.texts('property')) or None
    language = parameters.text('displayLanguage')

    def asked(name):
        return wanted is None or bool({name, ALL_PROPERTIES} & wanted)

    if wanted is None:
        properties = [{'code': 'inactive', 'valueBoolean': bool(concept.retired)}]
    else:
        properties = property_values(concept, version, None if ALL_PROPERTIES in wanted else wanted, related)
    return {
        'name': version.name, 'version': version.version,
        'display': display_of(concept, language) or fhir_code(concept.mnemonic),
        'code': fhir_code(concept.mnemonic), 'system': system,
        'abstract': False if asked('abstract') else None,
        'definition': definition_of(concept, language, version.default_locale) if wanted and asked(
            'definition') else None,
        'designations': designations_asked(concept, wanted),
        'properties': properties,
    }
