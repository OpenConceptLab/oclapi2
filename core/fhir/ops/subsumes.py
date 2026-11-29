"""
CodeSystem $subsumes (FHIR R4's $subsumes), version-neutral: how two codes of one code system version are related in
its hierarchy. core.fhir.adapters.r4 writes the answer as R4 Parameters.

- Input: codeA and codeB with system (and version), or codingA and codingB; either form on each side. A coding
  without a system is of `system`. At the type level both must name one code system, and a version named anywhere
  (version, a coding's) must be the same; at the instance level the id names it, as $lookup's does
  (CodeSystem/{id}/$subsumes), and any system or version named (a url|version, an OCL path's, too) must be its.
- The code system: at the type level, one the request carries in tx-resource first (EngineCodeSystem, through the
  request-scoped engine, core.fhir.engine.subsumes: complete ones only, by FHIR's version rules); else resolved as
  $lookup resolves it (core.fhir.resolve: a released version, the newest the caller is shown unless one is named; one
  the caller isn't shown answers as a missing one), a StoredCodeSystem. code_system() is where both are found.
- The codes: the version's concepts, retired ones included; in a code system that says it isn't case-sensitive, in
  upper or lower case too (locate_concept).
- The outcome: equivalent for the same code; subsumes when A is B's ancestor, subsumed-by when B is A's, else
  not-subsumed (siblings, cousins, two parents of one code). The ancestors are a walk up the hierarchy by the API's
  $cascade step (core.fhir.hierarchy), so subsumption is transitive and follows every parent. The hierarchy is read
  whatever its hierarchyMeaning: ICD-10, ICD-11 and ATC say grouped-by, and clients expect their chapters and
  blocks to subsume their codes. When neither walk finds the answer and one was cut at FHIR_SUBSUMES_HIERARCHY_LIMIT,
  it's too costly (422), never a guess.
- Errors, as the IG's tests have them: no code is a 400; no system at the type level a 400 (SUBSUMPTION_NO_SYSTEM,
  invalid-data); two code systems or versions a 400; a code system that doesn't resolve a 422 not-found; a code it
  doesn't hold a 404 code-invalid (invalid-code) naming the code and the code system, at the input it came in.
- Cost: resolution, the two concepts, and two walks up the hierarchy, each a query a concept; all within
  FHIR_SEARCH_TIMEOUT_MS, past which it's too costly.
"""
from rest_framework import status

from core.fhir import outcomes
from core.fhir.constants import SUBSUMPTION_TOO_COSTLY
from core.fhir.engine import operations as engine, subsumes as engine_subsumes
from core.fhir.hierarchy import ancestors
from core.fhir.ops.concepts import fhir_code, instance_version, is_system_of, locate_concept, system_of
from core.fhir.parameters import Coding
from core.fhir.resolve import UnresolvedError, path_version
from core.fhir.search import within_search_timeout

EQUIVALENT, SUBSUMES, SUBSUMED_BY, NOT_SUBSUMED = 'equivalent', 'subsumes', 'subsumed-by', 'not-subsumed'


class Side:  # pylint: disable=too-few-public-methods
    """One code of the two: its Coding, and the input it came in (codeA, or codingA), which issues about it name."""
    def __init__(self, parameters, letter):
        coding_name = f'coding{letter}'
        if coding_name in parameters:
            self.coding, self.expression = parameters.coding(coding_name), coding_name
        else:
            self.expression = f'code{letter}'
            self.coding = Coding(None, parameters.text(self.expression), None, None, None)
        if not self.coding.code:
            raise outcomes.InvalidError(f'$subsumes needs code{letter} or coding{letter}.', expression=self.expression)


class StoredCodeSystem:
    """A code system version OCL stores, as $subsumes reads it: its concepts, and their ancestors."""
    def __init__(self, version, named=None):
        self.version, self.system = version, system_of(version, named) or version.uri

    def concept(self, side):
        """The version's concept with the side's code (locate_concept), else a 404 naming the code and the code
        system: its canonical, else the url it was named by, else its OCL path."""
        concept = locate_concept(self.version, side.coding.code)
        if not concept:
            raise outcomes.CodeInvalidError(
                f"Unknown code '{fhir_code(side.coding.code)}' in the CodeSystem '{self.system}' version "
                f"'{self.version.version}'", expression=side.expression, tx_issue_type='invalid-code',
                message_id='Unknown_Code_in_Version')
        return concept

    def outcome(self, side_a, side_b):
        """
        equivalent, subsumes, subsumed-by or not-subsumed, from both walks up the hierarchy: too costly only when
        neither settles it and one of them was cut at the limit.
        """
        concept_a, concept_b = self.concept(side_a), self.concept(side_b)
        if concept_a.versioned_object_id == concept_b.versioned_object_id:
            return EQUIVALENT
        above_b, cut_b = ancestors(concept_b, self.version)
        if concept_a.versioned_object_id in above_b:
            return SUBSUMES
        above_a, cut_a = ancestors(concept_a, self.version)
        if concept_b.versioned_object_id in above_a:
            return SUBSUMED_BY
        if cut_a or cut_b:
            raise outcomes.TooCostlyError(SUBSUMPTION_TOO_COSTLY)
        return NOT_SUBSUMED


class EngineCodeSystem:  # pylint: disable=too-few-public-methods
    """A code system the request carries, as $subsumes reads it: through the engine, its failures as core.fhir's."""
    def __init__(self, provider, parameters, context):
        self.provider, self.parameters, self.context = provider, parameters, context

    def outcome(self, side_a, side_b):
        return engine.answer_of(lambda _parameters, context: engine_subsumes.outcome(
            context, self.provider, (side_a.coding.code, side_a.expression), (side_b.coding.code, side_b.expression)),
            self.parameters, self.context)


def engine_code_system(parameters, resolver, systems, version):
    """
    The code system the request carries in tx-resource for the system named (and the version named, by FHIR's version
    rules), as an EngineCodeSystem; None for a request that carries no tx-resource ($subsumes has no inline code
    system), or none for that system, which the stored path answers. Every system named must be that one.
    """
    if 'tx-resource' not in parameters or not engine.takes(parameters, resolver, 'CodeSystem', [s for s, _ in systems]):
        return None
    context = engine.context_for(parameters, resolver)
    url = systems[0][0].partition('|')[0]
    provider = engine.answer_of(lambda _parameters, found: engine_subsumes.code_system(found, url, version),
                                parameters, context)
    if provider is None:
        return None
    for system, expression in systems:
        if system.partition('|')[0] != url:
            raise outcomes.InvalidError(f"'{system}' is not the code system '{url}' this $subsumes is on.",
                                        expression=expression)
    return EngineCodeSystem(provider, parameters, context)


def systems_and_versions(parameters, sides):
    """(the systems, the versions) the request names, each with the input naming it, the empty ones left out."""
    systems = [(parameters.text('system'), 'system')] + [
        (side.coding.system, side.expression) for side in sides]
    versions = [(parameters.text('version'), 'version')] + [
        (side.coding.version, side.expression) for side in sides] + [
        (system.partition('|')[2] or path_version(system), expression)  # url|version, an OCL path's version
        for system, expression in systems if system]
    return [item for item in systems if item[0]], [item for item in versions if item[0]]


def code_system(parameters, resolver, instance_id, sides):
    """
    The code system version both codes are of: the instance; else the system the inputs name, in the version they
    name, one the request carries first (engine_code_system), else a stored one. Every system and version named must
    be that one's.
    """
    systems, versions = systems_and_versions(parameters, sides)
    if len({version for version, _ in versions}) > 1:
        raise outcomes.InvalidError('$subsumes compares two codes of one code system version: '
                                    f"'{versions[0][0]}' and '{versions[-1][0]}' are two.", expression=versions[-1][1])
    version_named = versions[0][0] if versions else None
    if instance_id:
        engine.refuse_supplements_on_stored(parameters)
        version = instance_version('CodeSystem', instance_id, version_named, resolver)
    else:
        if not systems or any(not side.coding.system for side in sides) and not parameters.text('system'):
            raise outcomes.InvalidError(
                '$subsumes needs the system the codes are from: system, or the codings\' system.',
                expression=next((side.expression for side in sides if not side.coding.system), 'system'),
                message_id='SUBSUMPTION_NO_SYSTEM')
        carried = engine_code_system(parameters, resolver, systems, version_named)
        if carried is not None:
            return carried
        engine.refuse_supplements_on_stored(parameters)
        try:
            version = resolver.resolve('CodeSystem', systems[0][0], version_named)
        except UnresolvedError as ex:
            raise outcomes.NotFoundError(
                str(ex.detail), tx_issue_type='not-found', status_code=status.HTTP_422_UNPROCESSABLE_ENTITY) from ex
    for system, expression in systems:
        if not is_system_of(system, version, None if instance_id else systems[0][0]):
            raise outcomes.InvalidError(
                f"'{system}' is not the code system '{system_of(version, systems[0][0])}' this $subsumes is on.",
                expression=expression)
    if version_named and version_named != version.version:
        raise outcomes.InvalidError(
            f"Version '{version_named}' is not the version '{version.version}' this $subsumes is on.",
            expression=versions[0][1])
    return StoredCodeSystem(version, None if instance_id else systems[0][0])


def subsumes(parameters, resolver, instance_id=None):
    """$subsumes for the resolver's base and caller, optionally on an instance."""
    sides = Side(parameters, 'A'), Side(parameters, 'B')
    return within_search_timeout(
        lambda: {'outcome': code_system(parameters, resolver, instance_id, sides).outcome(*sides)},
        SUBSUMPTION_TOO_COSTLY)
