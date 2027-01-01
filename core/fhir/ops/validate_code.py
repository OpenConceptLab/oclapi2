"""
CodeSystem and ValueSet $validate-code (SVCM ITI-99, FHIR R4's $validate-code), version-neutral: whether a code is
valid, with what OCL knows about it. core.fhir.adapters.r4 writes the answer as R4 Parameters.

- Resolution and access are core.fhir.resolve's (a released version, the newest the caller is shown unless one is
  named; public only at /fhir/; at an owner base, private ones to those who may view them); CodeSystem/{id} and
  ValueSet/{id} name theirs as a read does. A code system, value set or content the caller isn't shown answers exactly
  as one that doesn't exist.
- CodeSystem: the code in the version `url` (and `version`) names: result, and the code, system, version used and
  display; `display` must be one of the concept's names (ignoring case); a retired concept is valid but flagged
  inactive, with a warning. The code system is the instance, else url (and version), else a coding's system; a
  coding of another system is result false (invalid-data). A code system that doesn't resolve answers result false
  with a not-found issue and x-caused-by-unknown-system, as the IG's test cases have it, with or without a code. Then a
  code is required (400), and a url.
- ValueSet: membership is the resolved version's default expansion: the code, from a concept whose code system is
  `system` (and `systemVersion`), in a code system version the caller is shown, released or not. The version
  answered is a live release the caller is shown that holds the member's row: the expansion's explicit pin, then
  its evaluated pin, then the newest. A versioned-object row carries the concept's newest content, so it uses the
  newest holding release of another, not deleted, version, whatever the expansion pins; none without one (never HEAD
  or an unreleased version). Not a member: result false (not-in-vs), with what the code system itself says of the code
  (unknown system, unknown code, or its display). A value set that doesn't resolve is a 422 not-found OperationOutcome.
  Without url (and not at the instance level), the code is checked in its code system alone, as OCL has always answered.
- Issues carry the message ids of the IG's test cases (operationoutcome-message-id) and expressions, so clients and
  the parity suite compare them by kind; `message` joins their texts.
- A request that carries terminology resources (tx-resource, an inline valueSet or codeSystem) is answered by the
  request-scoped engine (core.fhir.engine), except that a url naming a stored value set none of them has comes back
  here. The engine reads stored code systems and value sets through core.fhir.stored, so a codeableConcept with
  several codings is the engine's too, at the type level, by the IG's rules for one (which coding decides, the issues
  for each); at the instance level, or while FHIR_WORKSPACE_TOGGLE is off, it's refused. Every other request is
  answered here, as before.
- Cost: a fixed number of queries whatever the size of the code system or value set, in at most
  FHIR_TX_TIME_LIMIT_MS, as for carried content (and by its batch's deadline): the first after a deploy reads from disk.
"""
import time

from django.conf import settings
from django.db.models import Case, Exists, IntegerField, OuterRef, Q, Value, When
from rest_framework import status

from core.collections.filters import codes_ignore_case
from core.collections.models import Expansion
from core.common.constants import HEAD
from core.common.fhir_helpers import to_ocl_path
from core.concepts.models import Concept
from core.fhir import outcomes
from core.fhir.constants import VALIDATION_TOO_COSTLY
from core.fhir.engine import messages, operations as engine, validate as engine_validate
from core.fhir.engine.context import StoredRepository
from core.fhir.engine.designations import INACTIVE as INACTIVE_STATUSES, designation_status
from core.fhir.ops.concepts import (
    code_q, coded_input, display_of, fhir_code, find_concept, has_name, instance_version, is_system_of, listed_concepts,
    listed_entry, mismatch, system_of)
from core.fhir.ops.lookup import code_system_version
from core.fhir.resolve import UnresolvedError
from core.fhir.search import within_search_timeout
from core.sources.models import Source

UNKNOWN_CODE_SYSTEM = 'x-caused-by-unknown-system'  # how CodeSystem $validate-code names an unknown system
UNKNOWN_VALUE_SET_SYSTEM = 'x-unknown-system'  # and ValueSet $validate-code


def issue(coding, part, kind, message_id, message):
    """An issue about one part of the code (code, system or display), of a kind in KINDS."""
    severity, code, tx_issue_type = KINDS[kind]
    return outcomes.issue(code, message, severity=severity, expression=coding.path(part),
                          tx_issue_type=tx_issue_type, message_id=message_id)


# kind: (severity, issue type, tx-issue-type), as the IG's test cases report each
KINDS = {
    'unknown-system': ('error', 'not-found', 'not-found'),
    'unknown-code': ('error', 'code-invalid', 'invalid-code'),
    'wrong-display': ('error', 'invalid', 'invalid-display'),
    'inactive-display': ('error', 'invalid', 'display-comment'),
    'inactive': ('warning', 'business-rule', 'code-comment'),
    'not-in-value-set': ('error', 'code-invalid', 'not-in-vs'),
    'other-system': ('error', 'invalid', 'invalid-data'),
}


def answer(coding, issues=(), **values):
    """
    The neutral answer: result (no error issue), the code and system asked about, what was found (version, display,
    inactive, the unknown system), the issues and the message their texts make.
    """
    issues = list(issues)
    return {
        'result': not any(item['severity'] in ('error', 'fatal') for item in issues),
        'message': '; '.join(item['details']['text'] for item in issues) or None,
        'code': fhir_code(coding.code), 'system': coding.system, **values, 'issues': issues,
    }


def unknown_system(coding, parameter, *more, **extra):
    """
    The answer for a code system that doesn't resolve, or that the caller isn't shown: the same for both, as it depends
    only on what was asked (the system, and the version named or url|version). `more` are issues after its own.
    """
    system, _, piped = coding.system.partition('|')
    version = coding.version or piped or None
    if version:
        message_id = 'UNKNOWN_CODESYSTEM_VERSION'
        message = f"A definition for CodeSystem '{system}' version '{version}' could not be found, " \
                  "so the code cannot be validated"
    else:
        message_id = 'UNKNOWN_CODESYSTEM'
        message = f"A definition for CodeSystem '{system}' could not be found, so the code cannot be validated"
    named = f'{system}|{version}' if version else system
    return answer(coding, [issue(coding, 'system', 'unknown-system', message_id, message), *more],
                  unknown=(parameter, named), **extra)


def unknown_code(coding, system, version):
    return issue(coding, 'code', 'unknown-code', 'Unknown_Code_in_Version',
                 f"Unknown code '{fhir_code(coding.code)}' in the CodeSystem '{system}' version '{version}'")


def found(coding, concept, version, language, listed=None, value_set=None):  # pylint: disable=too-many-arguments
    """
    The answer for a code its code system (or value set) holds: its version, display and inactive flag, with the issues
    of a display that isn't one of its names and of a retired concept. With the value set's own entry for the code
    (`listed`, core.fhir.ops.concepts.listed_entry, of `value_set`), its designations are displays too, as the engine
    reads a carried value set's entry (core.fhir.engine.validate): an active one is right, and one whose status is
    inactive (deprecated, withdrawn, retired) is no longer correct (INACTIVE_DISPLAY_FOUND); and a code it marks
    deprecated (valueset-deprecated, or a standards-status of deprecated or withdrawn) has a warning.
    """
    display = display_of(concept, language)
    issues = []
    if coding.display and not has_name(concept, coding.display):
        designation = listed_designation(listed, coding.display)
        standing = designation_status(designation.get('extension') or []) if designation is not None else None
        if designation is None:
            issues.append(issue(
                coding, 'display', 'wrong-display', 'Display_Name_for__should_be_one_of__instead_of',
                f"Wrong Display Name '{coding.display}' for {coding.system}#{fhir_code(coding.code)}: it should be one "
                f"of the concept's names, such as '{display}'"))
        elif standing in INACTIVE_STATUSES:
            issues.append(issue(coding, 'display', 'inactive-display', 'INACTIVE_DISPLAY_FOUND', messages.text(
                'INACTIVE_DISPLAY_FOUND', display=coding.display, code=fhir_code(coding.code), status=standing,
                correct=display)))
    if concept.retired:
        issues.append(issue(coding, 'code', 'inactive', 'INACTIVE_CONCEPT_FOUND',
                            f"The concept '{fhir_code(coding.code)}' has a status of inactive and its use should be "
                            "reviewed"))
    deprecated = engine_validate.deprecation_in(listed)
    if deprecated:
        issues.append(issue(coding, 'code', 'inactive', 'CONCEPT_DEPRECATED_IN_VALUESET', messages.text(
            'CONCEPT_DEPRECATED_IN_VALUESET', code=fhir_code(coding.code), system=coding.system,
            value_set=value_set_name(value_set), status=deprecated)))
    return answer(coding, issues, version=version, display=display, inactive=concept.retired or None)


def listed_designation(listed, display):
    """The designation a value set lists a code with whose value is the display (ignoring case, as has_name): an active
    one before one whose status is inactive, as the engine checks a display; None when none is"""
    matching = [item for item in (listed or {}).get('designation') or [] if isinstance(item.get('value'), str) and
                item['value'].casefold() == display.casefold()]
    return next((item for item in matching if designation_status(item.get('extension') or []) not in INACTIVE_STATUSES),
                matching[0] if matching else None)


def value_set_name(value_set):
    """How the answer names a value set version: canonical|version"""
    return f"{system_of(value_set, value_set.uri)}|{value_set.version}"


def in_code_system(coding, version, language):
    """The answer for a code in a code system version it resolved to."""
    system = system_of(version, coding.system)
    coding = coding._replace(system=system)
    concept = find_concept(version, coding.code)
    if not concept:
        return answer(coding, [unknown_code(coding, system, version.version)], version=version.version)
    return found(coding, concept, version.version, language)


def value_set_taken(parameters, resolver):
    """
    Whether the engine answers a ValueSet $validate-code (core.fhir.engine.operations.takes): it is about the value
    set its url or inline valueSet names; with neither, about the code system its code is validated in.
    """
    if parameters.get('url') or isinstance(parameters.get('valueSet'), dict):
        return engine.takes(parameters, resolver, 'ValueSet', [parameters.get('url')], inline='valueSet')
    return engine.takes(parameters, resolver, 'CodeSystem', engine.coding_systems(parameters))


def in_time(validate, parameters, resolver, instance_id):
    """The stored path's answer, within the time an operation on carried content has, and its batch's."""
    return within_search_timeout(
        lambda: validate(parameters, resolver, instance_id), VALIDATION_TOO_COSTLY,
        deadline=engine.deadline_from(time.monotonic(), settings.FHIR_TX_TIME_LIMIT_MS))


def validate_code_system(parameters, resolver, instance_id=None):
    """Validate a code in its system; resolve the system before requiring a code."""
    targets = [parameters.get('url')] if parameters.get('url') else engine.coding_systems(parameters)
    if not instance_id and (engine.takes(parameters, resolver, 'CodeSystem', targets,
                                         inline='codeSystem')
                            or engine.takes_codeable_concept(parameters, 'CodeSystem')):
        engine_answer = engine.run(engine_validate.validate_code_system, parameters, resolver)
        if not isinstance(engine_answer, StoredRepository):
            return engine_answer
        parameters = engine.for_stored_path(parameters, engine_answer, 'version')
    engine.refuse_supplements_on_stored(parameters)
    return in_time(validate_in_stored_code_system, parameters, resolver, instance_id)


def validate_in_stored_code_system(parameters, resolver, instance_id):
    coding = coded_input(parameters, 'url', 'version')
    # the code system validated against: the instance, else url and version, else the coding's
    target = coding._replace(
        system=parameters.text('url') or coding.system, version=parameters.text('version') or coding.version)
    version = None
    if instance_id or target.system:
        try:
            version = code_system_version(target, resolver, instance_id)
        except UnresolvedError:
            return unknown_system(target, UNKNOWN_CODE_SYSTEM, version=target.version)
    coding.require('code', 'A code to validate is required.')
    if version is None:
        raise outcomes.InvalidError('url is required with a code: the code system to validate it in.',
                                    expression=coding.parameter or 'url')
    conflict = mismatch(parameters, coding, version, 'url', instance_id)
    if conflict:
        severity, code, tx_issue_type = KINDS['other-system']
        return answer(coding, [outcomes.issue(
            code, f'{conflict[1]}: the code is not validated', severity=severity, expression=conflict[0],
            tx_issue_type=tx_issue_type)])
    return in_code_system(coding, version, parameters.text('displayLanguage'))


def system_q(field, system):
    """Q for concepts (through `field`) whose repository is the system: by canonical URL, or by an OCL path."""
    reference = to_ocl_path(system)
    if reference.startswith('/'):
        return Q(**{f'{field}__uri': reference if reference.endswith('/') else f'{reference}/'})
    return Q(**{f'{field}__canonical_url': system})


def named_by(system, shown):
    """
    (Q for concepts, Q for their concept-source links) the system names, as a read names a code system version: by the
    version's own canonical URL, else its repository's (HEAD's); an OCL path names every version of its repository.
    So a concept is the system's when its repository is, or has a version the caller is shown (`shown`) with that
    canonical URL of its own; and only the versions the system names are answered (as $expand reports a member).
    The repositories are found among sources alone, so the concepts are still read by their code first.
    """
    if to_ocl_path(system).startswith('/'):
        return system_q('parent', system), Q()
    renamed = shown.filter(canonical_url=system, mnemonic=OuterRef('parent__mnemonic')).filter(
        Q(organization_id=OuterRef('parent__organization_id')) | Q(user_id=OuterRef('parent__user_id')))
    inherited = Q(source__canonical_url__isnull=True) | Q(source__canonical_url='')
    return system_q('parent', system) | Exists(renamed), Q(source__canonical_url=system) | (
        inherited & Q(concept__parent__canonical_url=system))


def member(value_set, coding, resolver):
    """
    (the concept, the version of its code system) of the code in the value set version's default expansion, or None:
    a concept with the code (not deleted), of the system (in systemVersion, if named), in a code system version the
    caller is shown (not deleted), released or not, that the system names (named_by): the expansion defines the value
    set. The version answered is a live release the caller is shown that holds the member's row: the expansion's
    explicit pin, then its evaluated pin, then the newest. A versioned-object row, held only by HEAD, carries the
    concept's newest content, so it uses the newest holding release of another, not deleted, version, ignoring pins.
    None without one, never HEAD or an unreleased version. The concept answered is the member itself, as $expand
    shows it.
    The code's concepts are read first, by their code and only in code systems the caller is shown (so what hidden ones
    hold costs nothing), then looked for in the expansion by its (expansion, concept) index, so the cost doesn't grow
    with the size of the value set.
    """
    if not value_set.expansion_uri:
        return None
    concepts_named, versions_named = named_by(coding.system, resolver.viewable_rows(Source))
    concepts = dict(Concept.objects.filter(
        code_q('mnemonic', coding.code), concepts_named, resolver.shown_concepts(), is_active=True).values_list(
        'id', 'versioned_object_id'))
    concept_ids = list(Expansion.concepts.through.objects.filter(
        resolver.selected_shown(OuterRef('concept_id'), OuterRef('expansion_id')),
        expansion__uri=value_set.expansion_uri, concept_id__in=concepts).values_list('concept_id', flat=True))
    if not concept_ids:
        return None
    release = Q(source__released=True, source__retired=False) & ~Q(source__version=HEAD)
    links = Concept.sources.through.objects.filter(
        Exists(resolver.viewable_rows(Source).filter(id=OuterRef('source_id'))), source__is_active=True)
    # another version of a member's concept counts only while no release the caller is shown holds the member itself
    rows = links.filter(
        Q(concept_id__in=concept_ids) | ~Exists(links.filter(
            release, concept_id__in=concept_ids,
            concept__versioned_object_id=OuterRef('concept__versioned_object_id'))),
        versions_named,
        concept__versioned_object_id__in=sorted({concepts[concept_id] for concept_id in concept_ids}),
        concept__is_active=True)
    if coding.version:
        rows = rows.filter(source__version=coding.version)
    def pinned(versions):
        """Whether the link holds the member's row itself and the expansion pins its source."""
        return Case(When(Q(concept_id__in=concept_ids) & Exists(versions.through.objects.filter(
            expansion__uri=value_set.expansion_uri, source_id=OuterRef('source_id'))), then=Value(1)),
            default=Value(0), output_field=IntegerField())
    row = rows.annotate(
        release=Case(When(release, then=Value(1)), default=Value(0), output_field=IntegerField()),
        held=Case(When(concept_id__in=concept_ids, then=Value(1)), default=Value(0), output_field=IntegerField()),
        explicit=pinned(Expansion.explicit_source_versions), evaluated=pinned(Expansion.evaluated_source_versions),
    ).order_by('-release', '-held', '-explicit', '-evaluated', '-source__created_at', 'concept_id').values_list(
        'concept_id', 'concept__versioned_object_id', 'source__version', 'release').first()
    if not row:
        return None
    member_id = row[0] if row[0] in concept_ids else min(
        concept_id for concept_id in concept_ids if concepts[concept_id] == row[1])
    concept = Concept.objects.filter(id=member_id).select_related('parent').prefetch_related('names').first()
    return concept, row[2] if row[3] else None


def value_set_version(parameters, resolver, instance_id):
    """
    The value set version the request names; a url that doesn't resolve is a 422 not-found. At the instance level the id
    names it, and a url or valueSetVersion naming another one is a 400.
    """
    version, url = parameters.text('valueSetVersion'), parameters.text('url')
    if instance_id:
        value_set = instance_version('ValueSet', instance_id, version, resolver)
        if url and not is_system_of(url, value_set):
            raise outcomes.InvalidError(f"'{url}' is not the value set {instance_id} this $validate-code is on.",
                                        expression='url')
        for named, expression in ((version, 'valueSetVersion'), ((url or '').partition('|')[2], 'url')):
            if named and named != value_set.version:
                raise outcomes.InvalidError(
                    f"Version '{named}' is not the version '{value_set.version}' of the value set {instance_id}.",
                    expression=expression)
        return value_set
    try:
        return resolver.resolve('ValueSet', url, version)
    except UnresolvedError as ex:
        raise outcomes.NotFoundError(
            f"A definition for the value Set '{url}' could not be found", tx_issue_type='not-found',
            message_id='Unable_to_resolve_value_Set_', status_code=status.HTTP_422_UNPROCESSABLE_ENTITY) from ex


def validate_value_set(parameters, resolver, instance_id=None):
    """Validate value set membership for the resolver's caller; require a code and system first."""
    if not instance_id and (value_set_taken(parameters, resolver)
                            or engine.takes_codeable_concept(parameters, 'ValueSet')):
        engine_answer = engine.run(engine_validate.validate_value_set, parameters, resolver)
        if not isinstance(engine_answer, StoredRepository):
            return engine_answer
        parameters = engine.for_stored_path(parameters, engine_answer, 'valueSetVersion')
    engine.refuse_supplements_on_stored(parameters)
    return in_time(validate_in_stored_value_set, parameters, resolver, instance_id)


def validate_in_stored_value_set(parameters, resolver, instance_id):
    coding = coded_input(parameters, 'system', 'systemVersion')
    coding.require('code', 'A code to validate is required.')
    coding.require('system', 'system is required with a code: the code system the code is from.')
    language = parameters.text('displayLanguage')
    if not instance_id and not parameters.text('url'):
        try:
            return in_code_system(coding, resolver.resolve('CodeSystem', coding.system, coding.version), language)
        except UnresolvedError:
            return unknown_system(coding, UNKNOWN_CODE_SYSTEM, version=coding.version)

    value_set = value_set_version(parameters, resolver, instance_id)
    hit = member(value_set, coding, resolver)
    if not hit:
        return not_a_member(coding, value_set, resolver, language)
    code, ignore_case = fhir_code(hit[0].mnemonic), codes_ignore_case(hit[0].parent)
    listed = listed_entry(listed_concepts(value_set, None if ignore_case else {code}), coding.system, code, hit[1],
                          ignore_case)
    return found(coding, *hit, language, listed=listed, value_set=value_set)


def not_a_member(coding, value_set, resolver, language):
    """A code outside the value set: not-in-vs, with what its code system says of it."""
    name = value_set_name(value_set)
    outside = issue(coding, 'code', 'not-in-value-set', 'None_of_the_provided_codes_are_in_the_value_set_one',
                    f"The provided code '{coding.system}#{fhir_code(coding.code)}' was not found in the value set "
                    f"'{name}'")
    try:
        version = resolver.resolve('CodeSystem', coding.system, coding.version)
    except UnresolvedError:
        return unknown_system(coding, UNKNOWN_VALUE_SET_SYSTEM, outside)
    system = system_of(version, coding.system)
    concept = find_concept(version, coding.code)
    if not concept:
        return answer(coding, [unknown_code(coding, system, version.version), outside])
    return answer(coding, [outside], version=version.version, display=display_of(concept, language))
