"""
$validate-code on ValueSet and CodeSystem, by the HL7 Terminology Ecosystem IG (requirements.md, "$validate-code" and
"Code System Versions"): FHIR's answers over OCL's own evaluation of the request's resources and OCL's stored content,
in the request's workspace (core.fhir.workspace).

- What's validated: code + system (+ version, display), a Coding, or a CodeableConcept. A request naming none is
  refused (400). A CodeableConcept is valid when one of its codings is in the value set (or code system) and nothing
  is wrong with the others; its issues say what's wrong with each.
- The answer: result, then the code, system, version and display of the coding the answer rests on, inactive and
  status, normalized-code, the unknown code system (x-unknown-system when the value set doesn't name it,
  x-caused-by-unknown-system when the answer turned on it), the CodeableConcept as given, the issues (each at the part
  of the request it's about) and a message joining them. result is true when a coding validated and no issue is an
  error.
- Membership is one answer across the value set's includes, each evaluated by OCL for the one code
  (core.fhir.workspace.membership): in, out, or can't tell (an unknown code system or version). A code system and
  whether it has a code are as the workspace resolves and finds them. A code in two versions of a code system is
  checked against the version the coding names, else the one its display matches, else the newest.
- Versions: a coding's version must be the one the value set uses for its code system. The issue says why the value
  set uses it: because it says so, by the server's default (a warning), or because a version parameter made it.
  check-system-version that disagrees with the version used is an error.
- A code system that is a fragment can't say a code isn't in it: such a code is accepted, with a warning.
- Supplements: those the request names (useSupplement), those the value set declares (valueset-supplement) and the
  global ones the request carries apply to the code systems they supplement, so a display a supplement in use gives is
  valid (core.fhir.engine.supplemented). One named or declared that applies to none of the code system versions used is
  VALUESET_SUPPLEMENT_MISSING. A value set OCL stores is read as stored, so a supplement is refused there.
- A code in a reserved code space that no concept defines is a code of its code system: valid, with the display of
  the extension-codes supplement in use that defines it (another display is an error when that supplement is global,
  else a warning), or its space's default display, a placeholder any display may stand in for.
- Notes on the status of the code systems and value sets used (draft, experimental, deprecated, withdrawn), a
  case-only difference in a code and a code in a fragment are issues that don't make the message.
"""
from collections import namedtuple

from core.fhir.engine import messages
from core.fhir.engine.context import StoredRepository
from core.fhir.engine.designations import Designations
from core.fhir.engine.outcome import Issue, Issues
from core.fhir.engine.params import ParameterError
from core.fhir.engine.resources import is_absolute_url
from core.fhir.engine.versions import is_wildcard, matches as version_matches, newest, pick
from core.collections.models import Collection
from core.fhir.engine.definition import code_system_resolution, located
from core.fhir.workspace.membership import definitions_of, membership_of, target_value_set
from core.fhir.engine.supplemented import DISPLAY_ANY, DISPLAY_WARNS, check_imports, definition_bases, require_applied
from core.fhir.workspace.readers import readers_of
from core.fhir.workspace.requests import request_workspace

# Issues that report something without being a reason for the answer: they never make the message
NOT_IN_MESSAGE = {
    'MSG_DEPRECATED', 'MSG_DRAFT_SRC_STATUS', 'MSG_EXPERIMENTAL', 'MSG_WITHDRAWN', 'CONCEPT_DEPRECATED_IN_VALUESET',
    'UNKNOWN_CODE_IN_FRAGMENT', 'CODE_CASE_DIFFERENCE'}
VALUESET_DEPRECATED = 'http://hl7.org/fhir/StructureDefinition/valueset-deprecated'
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
# The concept statuses the answer reports (inactive says the rest)
REPORTED_STATUSES = ('retired', 'deprecated', 'withdrawn')
# The version parameters behind a version a value set was made to use, by how it was chosen
VERSION_RULES = {'forced': ('force',), 'default': ('default',), 'check': ('check',)}


class Coding(namedtuple('Coding', 'system version code display form index')):
    """
    One coding to validate, as given. form: 'code' (the code, system, version and display inputs), 'Coding' or
    'CodeableConcept' (index: its place among the CodeableConcept's codings).
    """

    def at(self, element=None):
        """The expression of one of its elements (code, system, version, display), or of the coding itself."""
        if self.form == 'code':
            return element or 'code'
        base = 'Coding' if self.form == 'Coding' else f'CodeableConcept.coding[{self.index}]'
        return f'{base}.{element}' if element else base


class Check:
    """One coding's validation: what was found, and the issues it raised."""

    def __init__(self, coding):
        self.coding = coding
        self.system = coding.system  # as given, or as inferred
        self.validated = False  # whether it had a code and a system to check
        self.member = None  # True (in, or accepted), False (out), None (can't tell)
        self.not_in = False  # whether to report it out of the value set
        self.provider = None  # the code system version it was checked in
        self.version = self.display = self.status = self.normalized = None
        self.inactive = False
        self.unknown = None  # (x-unknown-system or x-caused-by-unknown-system, the canonical)
        self.unknown_system = None  # (system, version) of an unknown code system: its issue depends on the others
        self.stored = None  # the StoredRepository the stored path answers for, when the engine can't read it
        self.source_version = None  # the version its code system resolved to, when it did
        self.weighed = set()  # the versions of its code system the coding was weighed against (a code in several)
        self.issues = []

    def add(self, severity, issue_code, tx_type, key, element=None, **values):  # pylint: disable=too-many-arguments
        """An issue about the coding, at one of its elements (or the coding itself)."""
        self.issues.append(messages.issue(severity, issue_code, tx_type, key, expression=self.coding.at(element),
                                          **values))

    def out(self):
        self.member, self.not_in = False, True

    def inactive_refused(self):
        """An inactive code where only active ones are wanted (activeOnly, or a value set leaving inactive ones out)."""
        self.add('error', 'business-rule', 'code-rule', 'STATUS_CODE_WARNING_CODE', 'code', code=self.coding.code)


def refused():
    return messages.issue('error', 'invalid', 'invalid-data', 'no_code_to_validate', http_status=400)


def canonical(url, version):
    return f'{url}|{version}' if version else url


CODING_ELEMENTS = ('system', 'version', 'code', 'display')


def coding_from(item, name, form, index=None):
    """A Coding input as validate reads it; one that isn't a Coding (its elements text) is a 400 naming the input."""
    if not isinstance(item, dict) or any(
            item.get(element) is not None and not isinstance(item.get(element), str) for element in CODING_ELEMENTS):
        raise ParameterError(messages.text('coding_not_coding', name=name), name)
    return Coding(*(item.get(element) or None for element in CODING_ELEMENTS), form, index)


def codings_of(params, code_system_url=None):
    """
    (form, [Coding], the CodeableConcept as given): what the request validates. On CodeSystem (code_system_url: the
    code system validated against, or ''), a code is in that code system; on ValueSet it needs a system, or
    inferSystem. Nothing to validate is refused.
    """
    concept = params.codeable_concept
    if concept is not None:
        codings = concept.get('coding', [])
        if not isinstance(codings, list):
            raise ParameterError(messages.text('codings_not_codings', name='codeableConcept'), 'codeableConcept')
        return 'CodeableConcept', [coding_from(item, f'codeableConcept.coding[{index}]', 'CodeableConcept', index)
                                   for index, item in enumerate(codings)], concept
    if params.coding is not None:
        return 'Coding', [coding_from(params.coding, 'coding', 'Coding')], None
    if params.code:
        on_value_set = code_system_url is None
        system = params.system if on_value_set else code_system_url
        if not system and not (on_value_set and params.infer_system):
            raise refused()
        version = params.system_version if on_value_set else params.version
        return 'code', [Coding(system, version, params.code, params.display, 'code', None)], None
    raise refused()


def same_version(one, other):
    """Whether two versions agree, either a wildcard (1.x.x) the other matches."""
    return version_matches(one, other) or version_matches(other, one)


def value_set_label(compose):
    """How messages name the value set: url|version, else (one given inline without a url) its id."""
    if compose.url:
        return canonical(compose.url, compose.version)
    resource = getattr(compose, 'resource', None)
    return f'#{resource.id}' if resource is not None and resource.id else 'given inline'


def deprecation_in(vs_concept):
    """The status a value set gives one of its concepts (valueset-deprecated, or a standards-status), or None."""
    for extension in (vs_concept or {}).get('extension') or []:
        value = extension.get('valueBoolean', extension.get('valueCode'))
        if extension.get('url') == VALUESET_DEPRECATED and str(value).lower() == 'true':
            return 'deprecated'
        if extension.get('url') == STANDARDS_STATUS and value in ('deprecated', 'withdrawn'):
            return value
    return None


def notes_for(resource, name, status):
    """Notes on one resource's status ({'status', 'standards_status', 'experimental'})."""
    keys = [key for key, applies in (
        ('MSG_DEPRECATED', status.get('standards_status') == 'deprecated'),
        ('MSG_WITHDRAWN', status.get('standards_status') == 'withdrawn'),
        ('MSG_DRAFT_SRC_STATUS', status.get('status') == 'draft'),
        ('MSG_EXPERIMENTAL', bool(status.get('experimental'))),
    ) if applies]
    return [messages.issue('information', 'business-rule', 'status-check', key, resource=resource, canonical=name)
            for key in keys]


def check_display(check, designations, languages, lenient):
    """The coding's display against the concept's displays, in the languages asked for."""
    coding = check.coding
    found = designations.check_display(coding.display, languages)
    named = {'system': check.system, 'code': coding.code, 'display': coding.display}
    severity = 'warning' if lenient else 'error'
    if found.kind == 'inactive':
        check.add(severity, 'invalid', 'display-comment', 'INACTIVE_DISPLAY_FOUND', 'display', code=coding.code,
                  display=coding.display, status=found.status, correct=check.display)
    elif found.kind == 'whitespace':
        check.add(severity, 'invalid', 'invalid-display', 'Display_Name_WS_for__should_be_one_of__instead_of',
                  'display', valid=found.valid, **named)
    elif found.kind == 'lang-none-ok':
        check.add('information', 'invalid', 'invalid-display', 'NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_OK', 'display',
                  languages=found.languages, **named)
    elif found.kind == 'lang-none-wrong':
        check.add(severity, 'invalid', 'invalid-display', 'NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_ERR', 'display',
                  languages=found.languages, valid=found.valid, **named)
    elif found.kind == 'wrong':
        check.add(severity, 'invalid', 'invalid-display', 'Display_Name_for__should_be_one_of__instead_of', 'display',
                  languages=found.languages, valid=found.valid, **named)


class Validation:
    """One $validate-code request: its inputs, the value set it's about (if any), and the check of each coding."""

    def __init__(self, context, compose=None, target=(None, None)):
        """compose: the value set's membership (core.fhir.workspace.membership.membership_of), on ValueSet;
        target: the code system (url, version) CodeSystem/$validate-code names."""
        self.context, self.params = context, context.params
        self.compose, (self.target, self.target_version) = compose, target
        self.label = value_set_label(compose) if compose is not None else None
        data = getattr(compose, 'data', None) or {}  # (a value set OCL stores is read through its expansion)
        self.inactive_excluded = (data.get('compose') or {}).get('inactive') is False
        self.language = data.get('language')
        self.languages = self.params.working_languages(getattr(compose, 'resource', None))

    def designations(self, provider, concept, vs_concept=None):
        """A concept's designations, with the value set's own for it (core.fhir.engine.designations)."""
        return Designations(provider, concept, vs_concept, self.language)

    def code_system(self, system, version=None, rules=True):
        """The code system a coding names (a CodeSystemResolution), as the request's workspace resolves it."""
        return code_system_resolution(self.context, self.context.workspace, system, version, rules)

    # --- every coding ---

    def started(self, check, inferring=False):
        """Whether the coding has a code and a system to check (or asks for its system to be inferred)."""
        coding = check.coding
        if not coding.code:
            check.add('warning', 'invalid', 'invalid-data',
                      'Coding_has_no_code' if coding.system else 'Coding_has_no_system_or_code__cannot_validate')
            return False
        check.validated = True
        if not coding.system and not inferring:
            check.add('warning', 'invalid', 'invalid-data', 'Coding_has_no_system__cannot_validate')
            check.out()
            return False
        return True

    def resolved(self, check, decides=False, rules=True):
        """
        The code system the coding names (core.fhir.engine.context.CodeSystemResolution), with the issues for one that
        can't be used. decides: whether the answer turns on that code system (the one validated against, or one the
        value set includes).
        rules: whether the version rules apply (not to a coding's own version, checked against the value set's).
        """
        coding = check.coding
        resolution = self.code_system(check.system, coding.version, rules=rules)
        check.stored = resolution.stored
        check.source_version = getattr(resolution, 'source_version', None) or check.source_version
        if resolution.reason == 'unknown-system':
            check.unknown = ('x-caused-by-unknown-system' if decides else 'x-unknown-system', check.system)
            check.unknown_system = (check.system, coding.version)  # its issue depends on the others (coding_issues)
        elif resolution.reason == 'unknown-version' and (coding.version or self.compose is None):
            # (on a value set, a version the coding doesn't name is the value set's includes' to report)
            check.issues.append(resolution.issue(expression=coding.at('system')))
            check.unknown = ('x-caused-by-unknown-system', canonical(check.system, coding.version or resolution.spec))
        elif resolution.reason in ('supplement', 'not-present'):
            check.issues.append(resolution.issue(expression=coding.at('system')))
            check.unknown = ('x-caused-by-unknown-system', check.system)
            check.member = False
        return resolution

    def concept(self, check, provider, concept, vs_concept=None):
        """What the answer says about the concept found for a coding: display, case, status and selectability."""
        coding = check.coding
        designations = self.designations(provider, concept, vs_concept)
        check.provider, check.version = provider, provider.version()
        check.display = designations.display_for(self.languages) or designations.default_display()
        if self.params.membership_only:
            check.inactive = provider.is_inactive(concept)
            return
        actual = provider.code(concept)
        if actual != coding.code:
            check.normalized = actual
            check.add('information', 'business-rule', 'code-rule', 'CODE_CASE_DIFFERENCE', 'code', code=coding.code,
                      correct=actual, system=check.system, version=check.version)
        self.status(check, provider, concept)
        if self.params.abstract is False and provider.is_abstract(concept):
            check.add('error', 'business-rule', 'code-rule', 'ABSTRACT_CODE_NOT_ALLOWED', 'code', system=check.system,
                      code=coding.code)
            check.out()
        rule = provider.display_rule(concept)  # a reserved code's display may be a placeholder, or one of several
        if coding.display and rule != DISPLAY_ANY:
            check_display(check, designations, self.languages,
                          self.params.lenient_display_validation or rule == DISPLAY_WARNS)

    @staticmethod
    def status(check, provider, concept):
        """Whether the concept is inactive or deprecated, as inactive and status report it."""
        status = provider.get_status(concept)
        if status in REPORTED_STATUSES:
            check.status = status
        if provider.is_inactive(concept):
            check.inactive = True
            check.add('warning', 'business-rule', 'code-comment', 'INACTIVE_CONCEPT_FOUND', code=check.coding.code,
                      status=status or 'inactive')
        elif provider.is_deprecated(concept):
            check.add('warning', 'business-rule', 'code-comment', 'DEPRECATED_CONCEPT_FOUND', code=check.coding.code,
                      status=status or 'deprecated')

    def unknown_code(self, check, provider, accepted=True):
        """
        A code its code system doesn't have: invalid, unless the code system is a fragment, which can't say a code
        isn't in it: then the code is accepted where the answer turns on that code system (accepted).
        """
        coding = check.coding
        check.provider, check.version = provider, provider.version()
        if provider.content_mode() == 'fragment':
            check.add('warning', 'code-invalid', 'invalid-code', 'UNKNOWN_CODE_IN_FRAGMENT', 'code', code=coding.code,
                      system=check.system, version=check.version)
            if accepted:
                check.member, check.not_in = True, False
            return
        check.member = False
        if self.params.membership_only:
            return
        if check.version:
            check.add('error', 'code-invalid', 'invalid-code', 'Unknown_Code_in_Version', 'code', code=coding.code,
                      system=check.system, version=check.version)
        else:
            check.add('error', 'code-invalid', 'invalid-code', 'Unknown_Code_in', 'code', code=coding.code,
                      system=check.system)

    # --- CodeSystem ---

    def in_code_system(self, check):
        """One coding against the code system it names (which must be the one validated against, if any)."""
        if not self.started(check):
            return
        coding = check.coding
        if self.target and check.system != self.target:
            check.add('error', 'invalid', 'invalid-data', 'coding_not_of_code_system', 'system', system=check.system,
                      url=self.target)
            check.member = False
            return
        if self.target_version and coding.version and not same_version(coding.version, self.target_version):
            check.add('error', 'invalid', 'invalid-data', 'coding_version_not_of_code_system', 'version',
                      system=check.system, version=coding.version, used=self.target_version)
            check.member = False
            return
        if self.target_version and coding.version and is_wildcard(coding.version) and \
                check.system not in self.params.version_rules.force:  # (a forced version decides by itself)
            known = self.context.code_system_versions(check.system)
            both = pick(coding.version, [version for version in known if version_matches(self.target_version, version)],
                        self.context.version_algorithm(check.system))
            if known and both is None:  # no release is both the version named and one the coding's wildcard names
                check.add('error', 'invalid', 'invalid-data', 'coding_version_not_of_code_system', 'version',
                          system=check.system, version=coding.version, used=self.target_version)
                check.member = False
                return
            check.coding = coding = coding._replace(version=both or coding.version)
        resolution = self.resolved(check, decides=True)
        provider = resolution.provider
        if provider is None:
            check.member = False
            return
        self.versions(check, resolution, resolution.version)
        concept = located(self.context.workspace, resolution, check.coding.code)
        if concept is None:
            self.unknown_code(check, provider)
            if check.member is False and not coding.version:  # not in it: no version it's of (its issue names one)
                check.version = None
            return
        check.member = True
        self.concept(check, provider, concept)
        if check.inactive and self.params.active_only:
            check.inactive_refused()
            check.member = False

    # --- ValueSet ---

    def in_value_set(self, check):
        """One coding against the value set."""
        coding = check.coding
        inferring = coding.form == 'code' and not coding.system and bool(self.params.infer_system)
        if not self.started(check, inferring):
            return
        if inferring and not self.infer(check):
            return
        if not is_absolute_url(check.system):
            check.add('error', 'invalid', 'invalid-data', 'Terminology_TX_System_Relative', 'system')
            check.unknown_system, check.unknown = (check.system, None), ('x-unknown-system', check.system)
            check.out()
            return
        membership = self.compose.matches(check.system, coding.code, coding.version)
        candidates = [member for member in membership.members
                      if coding.version and member.version == coding.version] or membership.members
        check.weighed = {member.version for member in candidates if member.version}
        included = bool(membership.members or membership.unknown)
        if not included and self.names_value_set(check):
            return
        if membership.result is True and not coding.version:
            self.member(check, self.picked(membership.members, coding), membership.members)  # (in the member's version)
            return
        own = self.resolved(check, decides=included, rules=not coding.version)
        unresolved = [item for item in membership.unknown if item.reason is not None]
        fragments = [item for item in membership.unknown if item.reason is None and
                     item.provider is not None and item.provider.content_mode() == 'fragment']
        if membership.result is True:
            self.member(check, self.picked(membership.members, coding), membership.members)
        elif membership.result is None and (unresolved or not fragments):
            self.unknown_includes(check, membership)
        elif membership.result is None:  # open only because an include is of a fragment: that fragment says
            fragment = next((item for item in fragments
                             if coding.version and same_version(coding.version, item.version)), fragments[0])
            self.versions(check, fragment, fragment.version)
            self.out_of_value_set(check, fragment, accepted=True)
        else:
            self.out_of_value_set(check, own)

    def names_value_set(self, check):
        """Whether the coding's system is a value set's url, not a code system's: an error of its own."""
        if self.code_system(check.system, rules=False).reason != 'unknown-system' or \
                self.context.workspace.resolve(Collection, check.system) is None:
            return False
        check.add('error', 'invalid', 'invalid-data', 'Terminology_TX_System_ValueSet2', 'system', system=check.system)
        check.out()
        return True

    def infer(self, check):
        """The code system of a code that asks for it to be inferred (inferSystem): the one the value set has it in."""
        code = check.coding.code
        systems = self.compose.systems_for_code(code)
        if len(systems) == 1:
            check.system = systems[0]
            return True
        check.out()
        if systems:
            check.add('error', 'not-found', 'cannot-infer', 'Unable_to_resolve_system__value_set_has_multiple_matches',
                      'code', code=code, value_set=self.label, systems=systems)
        else:
            check.add('error', 'not-found', 'cannot-infer', 'UNABLE_TO_INFER_CODESYSTEM', 'code', code=code,
                      value_set=self.label)
        return False

    def picked(self, members, coding):
        """The member a coding is checked against: of its version, else the one its display matches, else the newest."""
        if coding.version:
            members = [member for member in members if member.version == coding.version] or members
        if self.params.active_only:
            members = [member for member in members if member.provider is None or
                       not member.provider.is_inactive(member.concept)] or members
        if coding.display and len(members) > 1:
            members = [member for member in members if self.designations(
                member.provider, member.concept, member.vs_concept).check_display(
                coding.display, self.languages).kind == 'ok'] or members
        if len(members) > 1:
            latest = newest([member.version for member in members if member.version],
                            self.context.version_algorithm(members[0].system))
            return next((member for member in members if member.version == latest), members[0])
        return members[0]

    def member(self, check, member, members=()):
        """A coding the value set has (member: core.fhir.workspace.membership.Member, picked of `members`)."""
        check.member = True
        self.concept(check, member.provider, member.concept, member.vs_concept)
        resolution = member.source.resolution if member.source is not None else None
        if resolution is not None:
            self.versions(check, resolution, member.version)
        else:  # a stored import's member: only the version it's in, and each other release the import selected it in
            for version in dict.fromkeys([member.version or check.version, *(
                    item.version for item in members if item.version and (
                        item.source is None or item.source.resolution is None))]):
                self.checked_version(check, version)
        if check.inactive and self.params.active_only:
            check.inactive_refused()
            check.out()
        status = deprecation_in(member.vs_concept)
        if status:
            check.add('warning', 'business-rule', 'code-comment', 'CONCEPT_DEPRECATED_IN_VALUESET', 'code',
                      code=check.coding.code, system=check.system, value_set=self.label, status=status)

    def unknown_includes(self, check, membership):
        """The value set's includes of the coding's code system that can't be read: the answer can't tell."""
        check.member = None
        for resolution in membership.unknown:
            if resolution.reason == 'unknown-version':
                asked = resolution.spec or resolution.stated
                check.issues.append(resolution.issue(expression=check.coding.at('system')))
                check.unknown = ('x-caused-by-unknown-system', canonical(check.system, asked))
                self.versions(check, resolution, asked, known=False)
            elif resolution.reason == 'unknown-system':
                check.unknown_system = check.unknown_system or (check.system, None)
                check.unknown = ('x-caused-by-unknown-system', check.system)
            elif resolution.reason in ('not-present', 'supplement'):
                check.issues.append(resolution.issue(expression=check.coding.at('system')))
                check.unknown = ('x-caused-by-unknown-system', canonical(check.system, resolution.version))

    def out_of_value_set(self, check, resolution, accepted=False):
        """A coding the value set doesn't have (or, accepted, can't say it has): whether its code system (resolution)
        has the code, and why it's out."""
        check.out()
        provider = resolution.provider
        if provider is None:
            return
        concept = located(self.context.workspace, resolution, check.coding.code)
        if concept is None:
            self.unknown_code(check, provider, accepted)
            return
        self.concept(check, provider, concept)
        check.out()
        if provider.is_inactive(concept) and (self.params.active_only or self.inactive_excluded):
            check.inactive_refused()

    def versions(self, check, resolution, used, known=True):
        """
        The coding's version against the one the value set uses for its code system (known: whether that version
        exists), and check-system-version against the version used.
        """
        coding = check.coding
        if known:
            self.checked_version(check, used)
        if not coding.version or same_version(coding.version, used):
            return
        named = {'system': check.system, 'version': coding.version, 'used': used}
        if resolution.how == 'newest':
            check.add('warning', 'invalid', 'vs-invalid', 'VALUESET_VALUE_MISMATCH_DEFAULT', 'version', **named)
        elif resolution.how in VERSION_RULES:
            check.add('error', 'invalid', 'vs-invalid', 'VALUESET_VALUE_MISMATCH_CHANGED', 'version',
                      rule=self.version_rule(check.system, resolution.how) or used, **named)
        else:
            check.add('error', 'invalid', 'vs-invalid', 'VALUESET_VALUE_MISMATCH', 'version', **named)

    def checked_version(self, check, used):
        """check-system-version against the version used."""
        wanted = self.params.version_rules.check.get(check.system)
        if wanted and used and not version_matches(wanted, used):
            check.add('error', 'exception', 'version-error', 'VALUESET_VERSION_CHECK', 'version', system=check.system,
                      version=used, check=wanted)

    def version_rule(self, system, how):
        """The version, as given, of the version parameter that made the value set use a version of the system."""
        rules = self.params.version_rules
        return next((getattr(rules, kind)[system] for kind in VERSION_RULES[how] if system in getattr(rules, kind)),
                    None)

    # --- the answer ---

    def notes(self, checks):
        """Notes on the status of the code systems and value sets the answer used."""
        notes, seen = [], set()
        for provider in (check.provider for check in checks if check.provider is not None):
            name = canonical(provider.system(), provider.version())
            if name not in seen:
                seen.add(name)
                notes += notes_for('CodeSystem', name, provider.status())
        for info in self.compose.value_sets if self.compose is not None else ():
            notes += notes_for('ValueSet', canonical(info.url, info.version), {
                'status': info.status, 'experimental': info.experimental, 'standards_status': info.standards_status})
        return notes

    def coding_issues(self, check, decided):
        """
        A coding's issues as the answer reports them. In a CodeableConcept, a coding out of the value set is a note on
        that coding (the CodeableConcept's own issue says that none is in), and an unknown code system is a warning
        when another coding decided the answer.
        """
        coding, issues = check.coding, list(check.issues)
        in_concept = coding.form == 'CodeableConcept'
        if check.unknown_system:
            system, version = check.unknown_system
            if in_concept and decided:
                issues.append(messages.issue(
                    'warning', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM_CODING_NOT_CHECKED',
                    expression=coding.at('system'), system=canonical(system, version)))
            elif version:
                issues.append(messages.issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION_NONE',
                                             expression=coding.at('system'), system=system, version=version))
            else:
                issues.append(messages.issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM',
                                             expression=coding.at('system'), system=system))
        if self.compose is not None and check.not_in and coding.code:
            severity, tx_type = ('information', 'this-code-not-in-vs') if in_concept else ('error', 'not-in-vs')
            issues.append(messages.issue(
                severity, 'code-invalid', tx_type, 'None_of_the_provided_codes_are_in_the_value_set_one',
                expression=coding.at('code'), system=canonical(check.system or '', coding.version), code=coding.code,
                value_set=self.label))
        return issues

    def answer(self, form, checks, given):
        """The output parameters."""
        members = [check for check in checks if check.member is True]
        decided = next((check for check in members if not any(issue.severity == 'error' for issue in check.issues)),
                       members[0] if members else None)
        issues = Issues(self.compose.issues if self.compose is not None else ())
        for check in checks:
            for issue in self.coding_issues(check, decided is not None):
                issues.add(issue)
        undecidable = any(check.member is None and check.validated for check in checks) or (
            self.compose is not None and self.compose.issues)
        if form == 'CodeableConcept' and self.compose is not None and decided is None and not undecidable:
            issues.add(messages.issue('error', 'code-invalid', 'not-in-vs', 'TX_GENERAL_CC_ERROR_MESSAGE',
                                      value_set=self.label))
        for note in self.notes(checks):
            issues.add(note)
        result = decided is not None and not issues.has_errors()
        if form != 'CodeableConcept':
            shown, unknown = checks[0], checks[0].unknown
        else:
            shown = decided
            unknown = decided.unknown if decided else next((check.unknown for check in checks if check.unknown), None)
        return output(result, shown, unknown, given, issues)


def output(result, shown, unknown, given, issues):  # pylint: disable=too-many-arguments
    """The output parameters: result, what the answer rests on, the issues and the message joining them."""
    items = [{'name': 'result', 'valueBoolean': result}]
    if shown is not None:
        items += [{'name': name, key: value} for name, key, value in (
            ('code', 'valueCode', shown.coding.code),
            ('system', 'valueUri', shown.system),
            ('version', 'valueString', shown.version),
            ('display', 'valueString', shown.display),
            ('inactive', 'valueBoolean', shown.inactive or None),
            ('status', 'valueCode', shown.status),
            ('normalized-code', 'valueCode', shown.normalized),
        ) if value]
    if unknown:
        items.append({'name': unknown[0], 'valueCanonical': unknown[1]})
    if given is not None:
        items.append({'name': 'codeableConcept', 'valueCodeableConcept': given})
    reasons = [issue.message for issue in issues if issue.message_id not in NOT_IN_MESSAGE]
    if reasons:
        items.append({'name': 'message', 'valueString': '; '.join(reasons)})
    if len(issues):
        items.append({'name': 'issues', 'resource': issues.outcome()})
    return items


def used_systems(checks):
    """The code systems the validation used, in the versions it read or weighed a coding against (any version where it
    read none), to refuse a global supplement of one."""
    return [canonical(check.system, version) for check in checks if check.system
            for version in {check.version} | check.weighed]


def used_versions(workspace, checks):
    """The code system versions the codings were checked in: of the concept found (its reader's), else of the code
    system the coding names as it resolved; those a supplement the request names, or the value set declares, must apply
    to (core.fhir.engine.supplemented.require_applied)."""
    found = readers_of(workspace).versions_of([check.provider for check in checks if check.provider is not None])
    found += [check.source_version for check in checks if check.provider is None and
              check.source_version is not None and all(version.id != check.source_version.id for version in found)]
    return found


def membership_checking_supplements(context, workspace, value_set):
    """The value set's membership (membership_of); when reading it fails (a filter OCL can't apply, say), a
    supplement it, or one it imports, declares, or the request names, that applies to none of the code system versions
    its definitions resolve to is the reason given first (VALUESET_SUPPLEMENT_MISSING): one that would have given the
    property filtered on, say."""
    try:
        return membership_of(context, workspace, value_set)
    except Issue:
        definition = definitions_of(context, workspace).read(value_set)
        require_applied(workspace, definition_bases(definition), workspace.declaring)
        check_imports(workspace, definition, definition_bases)
        raise


def code_system_target(context):
    """The code system CodeSystem/$validate-code validates against, (url, version): url and version, else the
    inline codeSystem's; (None, None) when the request names none."""
    params, inline = context.params, context.resources.inline_code_system
    url, _, piped = (params.url or '').partition('|')
    if not url and inline is not None:
        return inline.url, params.version or inline.version
    return url or None, params.version or piped or None


def checked_in_code_systems(parameters, context, codings_read, target=(None, None)):
    """Each coding in its code system (target: the code system (url, version) all must be of), as the output
    parameters, over the request's workspace. codings_read: (form, [Coding], the CodeableConcept as given)."""
    form, codings, given = codings_read
    with request_workspace(context, parameters, context.stored.resolver) as workspace:
        validation = Validation(context, target=target)
        checks = [Check(coding) for coding in codings]
        for check in checks:
            context.check_time()
            validation.in_code_system(check)
        context.check_time()
        require_applied(workspace, used_versions(workspace, checks))
        if form != 'CodeableConcept' and checks and checks[0].stored is not None:
            return checks[0].stored
        return validation.answer(form, checks, given)


def validate_code_system(parameters, context):
    """CodeSystem/$validate-code: the output parameters."""
    url, version = code_system_target(context)
    form, codings, given = codings_of(context.params, url or '')
    if url or version:
        codings = [coding._replace(system=coding.system or url,
                                   version=version if coding.form == 'code' else coding.version or version)
                   for coding in codings]
    return checked_in_code_systems(parameters, context, (form, codings, given), target=(url, version))


def value_set_of(context):
    """The value set validated against: the inline valueSet, else the one url (and valueSetVersion, else
    default-valueset-version) names."""
    params = context.params
    if params.value_set is not None:
        return context.resources.inline_value_set
    url, _, piped = (params.url or '').partition('|')
    version = params.value_set_version or piped or params.default_value_set_versions.get(url) or None
    value_set = context.value_set(url, version) if url else None
    if value_set is None:
        raise messages.issue('error', 'not-found', 'not-found', 'Unable_to_resolve_value_Set_', http_status=404,
                             value_set=canonical(url, version))
    return value_set


def several_codings(params):
    """Whether the request validates a CodeableConcept of several codings (which the stored path refuses)."""
    codings = (params.codeable_concept or {}).get('coding')
    return isinstance(codings, list) and len(codings) > 1


def validate_value_set(parameters, context):
    """
    ValueSet/$validate-code: the output parameters, or the StoredRepository OCL answers for (a value set it stores,
    but for a CodeableConcept of several codings, checked against its stored expansion). With neither url nor valueSet,
    each coding is validated in its own code system. Membership is OCL's evaluation over the request's workspace
    (core.fhir.workspace.membership).
    """
    params = context.params
    if not params.url and params.value_set is None:
        return checked_in_code_systems(parameters, context, codings_of(params))
    with request_workspace(context, parameters, context.stored.resolver) as workspace:
        value_set = target_value_set(context, workspace)
        stored = isinstance(value_set, StoredRepository)
        if stored and not several_codings(params):
            return value_set  # the stored path answers, as it does without the request's resources
        if not stored:  # its declared supplements apply to its codes
            workspace.declaring = workspace.version_loaded(value_set)
        compose = membership_checking_supplements(context, workspace, value_set) if not stored else \
            membership_of(context, workspace, value_set)
        form, codings, given = codings_of(params)
        validation = Validation(context, compose)
        checks = [Check(coding) for coding in codings]
        for check in checks:
            context.check_time()
            validation.in_value_set(check)
        context.check_time()
        if stored:  # read as stored, which OCL doesn't present supplemented yet: a supplement is refused
            context.refuse_supplements(systems=used_systems(checks))
        else:
            require_applied(workspace, used_versions(workspace, checks), workspace.declaring)
            check_imports(workspace, compose.definition)
        return validation.answer(form, checks, given)
