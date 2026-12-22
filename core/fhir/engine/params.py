"""
The engine's inputs: what the terminology operations read from a request (core.fhir.parameters.FhirParameters, a
POSTed Parameters resource or a GET query alike), typed, read once when the request starts.

- Each malformed input is a ParameterError naming it, which core.fhir.engine.operations answers as a 400.
- The version parameters (system-version, check-system-version, force-system-version: canonical|version, repeating)
  are VersionRules by code system; default-valueset-version likewise by value set.
- The display language is the first of: the displayLanguage parameter, the value set's own displayLanguage
  (valueset-expansion-parameter), the Accept-Language header, ValueSet.language (the IG's languages.md). Its wildcard
  is on by default for $expand and off for validation. An invalid displayLanguage fails the request, as the IG words
  it; an invalid header is left out.

Each operation reads what it needs from TxParameters; inputs only one operation reads can be read from `parameters`.
"""
import re
from urllib.parse import unquote

from core.fhir.engine import messages
from core.fhir.engine.languages import LanguageError, Languages

EXPANSION_PARAMETERS = (
    'http://hl7.org/fhir/StructureDefinition/valueset-expansion-parameter',
    'http://hl7.org/fhir/tools/StructureDefinition/valueset-expansion-parameter',
)
RESOURCE_INPUTS = ('tx-resource', 'valueSet', 'codeSystem')
TEXTS = {'url': 'url', 'valueSetVersion': 'value_set_version', 'code': 'code', 'system': 'system',
         'version': 'version', 'systemVersion': 'system_version', 'display': 'display', 'filter': 'filter'}
FLAGS = {'inferSystem': 'infer_system', 'activeOnly': 'active_only',
         'lenient-display-validation': 'lenient_display_validation', 'valueset-membership-only': 'membership_only',
         'includeDesignations': 'include_designations', 'includeDefinition': 'include_definition',
         'excludeNested': 'exclude_nested'}


class ParameterError(ValueError):
    """An input that isn't what the operation takes."""

    def __init__(self, message, name):
        super().__init__(message)
        self.name = name


def value_set_parameters(value_set):
    """
    The expansion parameters a value set gives itself (valueset-expansion-parameter, on its compose or on the value
    set): [(name, value)], in order.
    """
    data = getattr(value_set, 'data', value_set)
    if not isinstance(data, dict):
        return []
    compose = data.get('compose') if isinstance(data.get('compose'), dict) else {}
    found = []
    for extension in [*(compose.get('extension') or []), *(data.get('extension') or [])]:
        if isinstance(extension, dict) and extension.get('url') in EXPANSION_PARAMETERS:
            parts = {part.get('url'): next((value for key, value in part.items() if key.startswith('value')), None)
                     for part in extension.get('extension') or [] if isinstance(part, dict)}
            if isinstance(parts.get('name'), str) and parts['name']:
                found.append((parts['name'], parts.get('value')))
    return found


def canonical_and_version(value, name):
    """A canonical|version input split in two; one without both is malformed."""
    canonical, _, version = value.partition('|') if isinstance(value, str) else ('', '', '')
    if not canonical or not version:
        raise ParameterError(f"'{name}' must be a canonical with its version (url|version), got '{value}'.", name)
    return canonical, version


class VersionRules:
    """The version parameters, each by code system: system-version (a default), check-system-version, and
    force-system-version (an override)."""

    NAMES = {'default': 'system-version', 'check': 'check-system-version', 'force': 'force-system-version'}

    def __init__(self, default=None, check=None, force=None):
        self.default, self.check, self.force = default or {}, check or {}, force or {}

    @classmethod
    def from_parameters(cls, parameters):
        rules = {}
        for kind, name in cls.NAMES.items():
            rules[kind] = {}
            for value in parameters.getlist(name):
                system, version = canonical_and_version(value, name)
                rules[kind].setdefault(system, version)
        return cls(**rules)

    def name(self, kind):
        return self.NAMES[kind]

    def given(self, kind, system):
        """The rule of this kind for the code system as the request gave it (system|version), or None."""
        version = getattr(self, kind).get(system)
        return f'{system}|{version}' if version else None

    def __bool__(self):
        return bool(self.default or self.check or self.force)


class TxParameters:  # pylint: disable=too-many-instance-attributes
    """A request's inputs, typed."""

    def __init__(self, parameters, validating=True):
        self.parameters, self.validating = parameters, validating
        self.refuse_nul()
        self.headers = getattr(parameters, 'headers', None) or {}
        for name, attribute in TEXTS.items():
            setattr(self, attribute, self.text(name))
        for name, attribute in FLAGS.items():
            setattr(self, attribute, bool(self.flag(name)))
        self.abstract = self.flag('abstract')
        self.count, self.offset = self.whole_number('count'), self.whole_number('offset')
        self.value_set, self.code_system = self.resource('valueSet'), self.resource('codeSystem')
        self.coding = self.coding_input('coding')
        self.codeable_concept = self.dict_input('codeableConcept')
        self.designations, self.properties = self.texts('designation'), self.texts('property')
        self.use_supplements = self.texts('useSupplement')
        self.version_rules = VersionRules.from_parameters(parameters)
        self.default_value_set_versions = dict(
            canonical_and_version(value, 'default-valueset-version')
            for value in parameters.getlist('default-valueset-version'))
        self.display_language = self.languages_of(self.text('displayLanguage'))

    def refuse_nul(self):
        """No text the database may be asked for has a NUL character (percent-encoded or not), which it takes none of.
        A code with one is left as it is: it's a code nothing defines."""
        for name, value in self.given():
            texts = [value]
            if name.lower().endswith('code'):
                continue
            if name.lower().endswith('coding') and isinstance(value, str):  # system|code
                texts = [value.partition('|')[0]] if '|' in value else []
            elif isinstance(value, dict):  # a Coding, or a CodeableConcept's
                codings = value.get('coding') if isinstance(value.get('coding'), list) else [value]
                texts = [coding.get(part) for coding in codings if isinstance(coding, dict)
                         for part in ('system', 'version')]
            if any(isinstance(text, str) and '\x00' in unquote(text) for text in texts):
                raise ParameterError(f"'{name}' has a NUL character (U+0000), which FHIR does not allow.", name)

    # --- reading one input ---
    def text(self, name):
        value = self.parameters.get(name)
        if value is None or value == '':
            return None
        if not isinstance(value, str):
            raise ParameterError(f"'{name}' must be text.", name)
        return value

    def texts(self, name):
        values = [value for value in self.parameters.getlist(name) if value not in (None, '')]
        if not all(isinstance(value, str) for value in values):
            raise ParameterError(f"'{name}' must be text.", name)
        return values

    def flag(self, name):
        """A boolean input: true or false (text in any case, or a boolean); None when it isn't given."""
        value = self.parameters.get(name)
        if value is None or value == '':
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ('true', 'false'):
            return value.lower() == 'true'
        raise ParameterError(f"'{name}' must be true or false, got '{value}'.", name)

    def whole_number(self, name):
        value = self.parameters.get(name)
        if value is None or value == '':
            return None
        if isinstance(value, str) and re.fullmatch(r'[0-9]{1,9}', value):
            return int(value)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        raise ParameterError(f"'{name}' must be a whole number, got '{value}'.", name)

    def dict_input(self, name):
        value = self.parameters.get(name)
        if value is not None and not isinstance(value, dict):
            raise ParameterError(f"'{name}' must be a {name[0].upper()}{name[1:]}.", name)
        return value

    def resource(self, name):
        value = self.parameters.get(name)
        if value is not None and not isinstance(value, dict):
            raise ParameterError(f"'{name}' must be a resource.", name)
        return value

    def coding_input(self, name):
        """A Coding: a dict, or in a GET a system|code token (split at its first |); its parts must be text."""
        value = self.parameters.get(name)
        if isinstance(value, str):
            system, _, code = value.partition('|') if '|' in value else ('', '', value)
            value = {'system': system, 'code': code} if system else {'code': code}
        if value is not None and not (isinstance(value, dict) and all(
                value.get(part) is None or isinstance(value.get(part), str)
                for part in ('system', 'code', 'version', 'display'))):
            raise ParameterError(f"'{name}' must be a Coding.", name)
        return value

    # --- languages ---
    def languages_of(self, text):
        """displayLanguage as Languages; invalid, it fails the request."""
        if not text:
            return None
        try:
            return Languages.parse(text, wildcard=not self.validating)
        except LanguageError as error:
            raise messages.issue('error', 'processing', 'invalid-display', 'INVALID_DISPLAY_NAME', http_status=400,
                                 value=error.value) from error

    def working_languages(self, value_set=None):
        """The languages displays are wanted in, by the IG's precedence, or None when nothing says."""
        if self.display_language is not None:  # even only a wildcard and languages ruled out decides
            return self.display_language
        own = next((value for name, value in value_set_parameters(value_set) if name == 'displayLanguage'), None)
        data = getattr(value_set, 'data', value_set)
        for text in (own, self.headers.get('Accept-Language'), data.get('language') if isinstance(data, dict)
                     else None):
            if isinstance(text, str) and text:
                try:
                    return Languages.parse(text, wildcard=not self.validating)
                except LanguageError:
                    continue
        return None

    def given(self):
        """The inputs as given, but the terminology resources: [(name, value)], in order."""
        return [(name, value) for name, value in self.parameters.items if name not in RESOURCE_INPUTS]
