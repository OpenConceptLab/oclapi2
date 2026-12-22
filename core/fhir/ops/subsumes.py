"""
CodeSystem $subsumes (FHIR R4's $subsumes), version-neutral: how two codes of one code system version are related in
its hierarchy. core.fhir.adapters.r4 writes the answer as R4 Parameters.

- Input: codeA and codeB with system (and version), or codingA and codingB; either form on each side. A coding
  without a system is of `system`. At the type level both must name one code system, and a version named anywhere
  (version, a coding's) must be the same; at the instance level the id names it, as $lookup's does
  (CodeSystem/{id}/$subsumes), and any system or version named (a url|version, an OCL path's, too) must be its.
- The code system: at the type level, one the request carries in tx-resource first (a CarriedCodeSystem, loaded in
  the request's workspace, core.fhir.workspace, and read through its loaded rows as a stored one is: complete or
  fragment ones only, by FHIR's version rules through OCL's resolution); else resolved as $lookup resolves it
  (core.fhir.resolve: a released version, the newest the caller is shown unless one is named; one the caller isn't
  shown answers as a missing one), a StoredCodeSystem. outcome() is where both are found; a carried one's outcome is
  worked out while its workspace is open.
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
  doesn't hold a 404 code-invalid (invalid-code) naming the code and the code system, at the input it came in. A
  carried code system the request names in a version it doesn't carry, or that holds no concepts (content not
  present, example, a supplement), is an error, as is a supplement it would use.
- Cost: resolution, the two concepts, and two walks up the hierarchy, a query a level each; all within
  FHIR_SEARCH_TIMEOUT_MS, past which it's too costly. A carried code system's are within the engine's time instead
  (FHIR_TX_TIME_LIMIT_MS), loading it included, as the engine's other operations are.
"""
from rest_framework import status

from core.fhir import outcomes
from core.fhir.constants import SUBSUMPTION_TOO_COSTLY
from core.fhir.engine import messages, operations as engine
from core.fhir.hierarchy import ancestors
from core.fhir.ops.concepts import fhir_code, instance_version, is_system_of, locate_concept, system_of
from core.fhir.parameters import Coding
from core.fhir.resolve import UnresolvedError, path_version
from core.fhir.search import within_search_timeout
from core.fhir.engine.definition import code_system_resolution
from core.fhir.workspace.readers import Readers
from core.fhir.workspace.requests import request_workspace

EQUIVALENT, SUBSUMES, SUBSUMED_BY, NOT_SUBSUMED = 'equivalent', 'subsumes', 'subsumed-by', 'not-subsumed'
USABLE_CONTENT = ('complete', 'fragment')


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


class CarriedCodeSystem(StoredCodeSystem):
    """
    A code system the request carries, loaded in its workspace: $subsumes reads its loaded rows as it reads a stored
    one's ($cascade's step), and names a code it doesn't define as the IG does (Unknown_Code_in, or
    Unknown_Code_in_Version when it has a version).
    """
    def __init__(self, resolution, named):
        super().__init__(resolution.source_version, named)
        self.system, self.resolution = named, resolution

    def concept(self, side):
        concept = Readers.locate_carried(self.version, self.resolution.provider, side.coding.code)
        if concept is None:
            version = self.resolution.version
            raise messages.issue(
                'error', 'code-invalid', 'invalid-code', 'Unknown_Code_in_Version' if version else 'Unknown_Code_in',
                expression=side.expression, http_status=404, code=side.coding.code, system=self.system,
                **({'version': version} if version else {}))
        return concept


def carried_code_system(context, workspace, url, version):
    """The code system the request carries for the system (and version) named, by FHIR's version rules through OCL's
    resolution, as a CarriedCodeSystem; None for one OCL stores, or that nobody has: the stored path answers."""
    resolution = code_system_resolution(context, workspace, url, version)
    if resolution.row is not None or resolution.provider is None and resolution.unknown_system:
        return None
    if resolution.provider is None:
        raise resolution.issue(expression='system', status=404)
    provider = resolution.provider
    context.refuse_supplements(systems=[f'{url}|{provider.version()}' if provider.version() else url])
    if provider.content_mode() not in USABLE_CONTENT:
        raise messages.issue('error', 'not-supported', 'not-supported', 'subsumes_content', expression='system',
                             http_status=422, system=url, content=provider.content_mode())
    return CarriedCodeSystem(resolution, url)


def carried_outcome(parameters, resolver, systems, version, sides):  # pylint: disable=too-many-arguments
    """
    The outcome for a code system the request carries in tx-resource for the system named, worked out in its
    workspace; None for a request that carries no tx-resource ($subsumes has no inline code system), or none for that
    system, which the stored path answers. Every system named must be that one.
    """
    if 'tx-resource' not in parameters or not within_search_timeout(
            lambda: engine.takes(parameters, resolver, 'CodeSystem', [s for s, _ in systems]), SUBSUMPTION_TOO_COSTLY):
        return None
    engine.refuse_when_off(parameters)
    url = systems[0][0].partition('|')[0]

    def answer(_parameters, context):
        with request_workspace(context, parameters, resolver) as workspace:
            found = carried_code_system(context, workspace, url, version)
            if found is None:
                return None
            for system, expression in systems:
                if system.partition('|')[0] != url:
                    raise outcomes.InvalidError(f"'{system}' is not the code system '{url}' this $subsumes is on.",
                                                expression=expression)
            return found.outcome(*sides)
    return engine.timed_answer(answer, parameters, engine.context_for(parameters, resolver))


def systems_and_versions(parameters, sides):
    """(the systems, the versions) the request names, each with the input naming it, the empty ones left out."""
    systems = [(parameters.text('system'), 'system')] + [
        (side.coding.system, side.expression) for side in sides]
    versions = [(parameters.text('version'), 'version')] + [
        (side.coding.version, side.expression) for side in sides] + [
        (system.partition('|')[2] or path_version(system), expression)  # url|version, an OCL path's version
        for system, expression in systems if system]
    return [item for item in systems if item[0]], [item for item in versions if item[0]]


def stored_outcome(resolver, instance_id, sides, systems, versions):
    """
    The outcome for the stored code system version both codes are of: the instance; else the system the inputs name, in
    the version they name. Every system and version named must be that one's.
    """
    version_named = versions[0][0] if versions else None
    if instance_id:
        version = instance_version('CodeSystem', instance_id, version_named, resolver)
    else:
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
    return StoredCodeSystem(version, None if instance_id else systems[0][0]).outcome(*sides)


def subsumes(parameters, resolver, instance_id=None):
    """$subsumes for the resolver's base and caller, optionally on an instance: by the code system the request carries
    for the system named (carried_outcome), else by a stored one (stored_outcome), each within its own time."""
    sides = Side(parameters, 'A'), Side(parameters, 'B')
    systems, versions = systems_and_versions(parameters, sides)
    if len({version for version, _ in versions}) > 1:
        raise outcomes.InvalidError('$subsumes compares two codes of one code system version: '
                                    f"'{versions[0][0]}' and '{versions[-1][0]}' are two.", expression=versions[-1][1])
    if not instance_id:
        if not systems or any(not side.coding.system for side in sides) and not parameters.text('system'):
            raise outcomes.InvalidError(
                '$subsumes needs the system the codes are from: system, or the codings\' system.',
                expression=next((side.expression for side in sides if not side.coding.system), 'system'),
                message_id='SUBSUMPTION_NO_SYSTEM')
        carried = carried_outcome(parameters, resolver, systems, versions[0][0] if versions else None, sides)
        if carried is not None:
            return {'outcome': carried}
    engine.refuse_supplements_on_stored(parameters)
    return within_search_timeout(
        lambda: {'outcome': stored_outcome(resolver, instance_id, sides, systems, versions)}, SUBSUMPTION_TOO_COSTLY)
