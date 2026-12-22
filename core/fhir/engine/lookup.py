"""
CodeSystem $lookup on a code system the request carries (tx-resource) or FHIR's own, as the HL7 Terminology Ecosystem
IG sets it out (requirements.md, $lookup), over OCL's own model of it: the request's workspace (core.fhir.workspace)
loads the code system into OCL's tables, the concept is found in its loaded rows, its hierarchy read from them as the
API's $cascade reads it (core.fhir.hierarchy), and what OCL's model doesn't hold (a designation's use system, typed
property values) from the resource beside them (core.fhir.workspace.readers). The answer is its output parameters, the
same in R4 and R5. A code system OCL stores is the stored path's (core.fhir.ops.lookup): it is handed back
(StoredRepository).

- The concept: code and system (and version), or coding. The code system is resolved by FHIR's version rules
  through OCL's resolution (core.fhir.engine.definition.code_system_resolution): the version named, else the newest. An
  unknown code system, or version, is a 404; a code it doesn't define is a 404 naming the code and the code system.
- Always: code (as asked), system, name, version (when it has one), and display, the best one for the display
  languages (displayLanguage, else Accept-Language). A language the code system has no display in is a warning.
- What else, by `property` (repeating): with none, the definition, the designations, inactive and the hierarchy
  (parent and child, as HL7's lookup cases of a hierarchical code system have them; the stored path leaves them out
  unless they're asked for, as a stored concept can have thousands of children); with `*`, every
  one of them, abstract, the hierarchy (parent and child, each with its display as description), notSelectable when
  the code system says, status when the concept has one, and the code system's own properties; else just those
  named. A property it doesn't know is ignored. A concept that isn't selectable is always abstract, with
  notSelectable true.
- Designations: the display, in the code system's language, as preferredForLanguage; then each designation with its
  language and use; then each a supplement in use adds, with its source (core.fhir.engine.supplemented).
- Supplements: those the request names (useSupplement) and the global ones it carries for the code system's version
  apply (ExpansionEvaluation.supplements_for), each a used-supplement; one named that applies to none of it is
  VALUESET_SUPPLEMENT_MISSING.
- A code in a reserved code space that no concept defines is found too, with the names of the extension-codes
  supplement in use that defines it, else its space's default display (core.fhir.engine.supplemented).
"""
from core.fhir.engine import messages
from core.fhir.engine.api import CONCEPT_PROPERTIES
from core.fhir.engine.context import StoredRepository
from core.fhir.hierarchy import related
from core.fhir.engine.definition import code_system_resolution
from core.fhir.engine.supplemented import require_applied
from core.fhir.workspace.readers import Readers
from core.fhir.workspace.requests import request_workspace

PREFERRED_FOR_LANGUAGE = {'system': 'http://terminology.hl7.org/CodeSystem/hl7TermMaintInfra',
                          'code': 'preferredForLanguage', 'display': 'Preferred For Language'}
DEFAULT_PROPERTIES = ('definition', 'designation', 'inactive', 'parent', 'child')
# the properties $lookup answers from the provider itself, not from the concept's own property values
OWN_ANSWER = ('parent', 'child', 'inactive', 'notSelectable', 'status')


def asked_concept(parameters):
    """(code, system, version) the request names: code and system, else the coding."""
    coding = parameters.get('coding')
    if parameters.get('code') in (None, '') and isinstance(coding, dict):
        return coding.get('code'), coding.get('system'), coding.get('version') or parameters.text('version')
    return parameters.text('code'), parameters.text('system'), parameters.text('version')


def value_part(value):
    """A property value's value[x] as a part named value."""
    key = next((key for key in value if key.startswith('value')), None)
    return {'name': 'value', key: value[key]} if key else None


def property_parameter(code, value, description=None):
    parts = [{'name': 'code', 'valueCode': code}, value]
    if description:
        parts.append({'name': 'description', 'valueString': description})
    return {'name': 'property', 'part': parts}


def meaning(code, definitions):
    """What a property code means: the concept-properties property its definition's uri names, else (with no
    definition) its code; another uri is the code system's own property."""
    definition = definitions.get(code)
    if definition is None:
        return code
    uri = definition.get('uri') or ''
    return uri.partition('#')[2] if uri.startswith(CONCEPT_PROPERTIES + '#') else None


class Lookup:  # pylint: disable=too-few-public-methods
    """One $lookup of a concept in a code system provider."""

    def __init__(self, provider, concept, asked):
        self.provider, self.concept = provider, concept
        self.asked = asked  # the property codes asked for: None for none
        self.definitions = {item.get('code'): item for item in provider.property_definitions()}

    def wants(self, name):
        """Whether a property is asked for: by its standard code, or by the code the code system declares it under."""
        if self.asked is None:
            return name in DEFAULT_PROPERTIES
        return '*' in self.asked or name in self.asked or any(
            code in self.asked for code in self.definitions if meaning(code, self.definitions) == name)

    def declares(self, standard):
        """Whether the code system declares the standard property (by its concept-properties uri)."""
        return any(meaning(code, self.definitions) == standard for code in self.definitions)

    def parents(self):
        return self.provider.parents(self.concept)

    def children(self):
        return self.provider.children(self.concept)

    def related(self, name, concepts):
        provider = self.provider
        return [property_parameter(name, {'name': 'value', 'valueCode': provider.code(item)}, provider.display(item))
                for item in concepts]

    def properties(self):
        provider, concept = self.provider, self.concept
        answer = []
        if self.wants('parent'):
            answer += self.related('parent', self.parents())
        if self.wants('child'):
            answer += self.related('child', self.children())
        if self.wants('inactive'):
            answer.append(property_parameter(
                'inactive', {'name': 'value', 'valueBoolean': provider.is_inactive(concept)}))
        abstract = provider.is_abstract(concept)
        if abstract or self.wants('notSelectable') and self.declares('notSelectable'):
            answer.append(property_parameter('notSelectable', {'name': 'value', 'valueBoolean': abstract}))
        status = provider.get_status(concept) if self.wants('status') else None
        if status:
            answer.append(property_parameter('status', {'name': 'value', 'valueCode': status}))
        for value in provider.properties(concept):
            code = value.get('code')
            if meaning(code, self.definitions) in OWN_ANSWER or not self.wants(code):
                continue
            part = value_part(value)
            if part:
                answer.append(property_parameter(code, part))
        return answer

    def designations(self):
        provider = self.provider
        answer = []
        for item in provider.designations(self.concept):
            language = item.language if item.is_display or not item.inherited else None
            use = PREFERRED_FOR_LANGUAGE if item.is_display else item.use
            parts = ([{'name': 'language', 'valueCode': language}] if language else []) + \
                ([{'name': 'source', 'valueCanonical': item.source}] if item.source else []) + \
                ([{'name': 'use', 'valueCoding': use}] if use else []) + [{'name': 'value', 'valueString': item.value}]
            answer.append({'name': 'designation', 'part': parts})
        return answer

    def display(self, languages):
        """The best display for the languages, and a warning when the code system has none in a language asked."""
        provider, concept = self.provider, self.concept
        display = provider.display(concept, languages) if languages else None
        warning = None
        asked = [item.code for item in getattr(languages, 'languages', []) if item.code and item.code != '*']
        if asked and not self.has_language(asked):
            warning = messages.text('lookup_language_none', system=provider.system(), language=', '.join(asked))
        return display or provider.display(concept), warning

    def has_language(self, codes):
        """Whether the concept has a display or designation in one of the languages (by their primary tags)."""
        provider = self.provider
        held = {(item.language or (provider.default_language() if item.is_display else '') or '').lower()
                for item in provider.designations(self.concept)}
        held |= {tag.split('-')[0] for tag in held}
        return any(code.lower() in held or code.lower().split('-')[0] in held for code in codes)

    def answer(self, code, languages):
        provider, concept = self.provider, self.concept
        display, warning = self.display(languages)
        answer = [{'name': 'code', 'valueCode': code}, {'name': 'system', 'valueUri': provider.system()},
                  {'name': 'name', 'valueString': provider.name()}]
        if provider.version():
            answer.append({'name': 'version', 'valueString': provider.version()})
        if display:
            answer.append({'name': 'display', 'valueString': display})
        abstract = provider.is_abstract(concept)
        if abstract or self.asked is not None and '*' in self.asked:
            answer.append({'name': 'abstract', 'valueBoolean': abstract})
        definition = provider.definition(concept) if self.wants('definition') else None
        if definition:
            answer.append({'name': 'definition', 'valueString': definition})
        if self.wants('designation'):
            answer += self.designations()
        answer += self.properties()
        answer += [{'name': 'used-supplement', 'valueCanonical': canonical}
                   for canonical in sorted(provider.supplements())]
        if warning:
            answer.append({'name': 'warning', 'valueString': warning})
        return answer


class LoadedLookup(Lookup):
    """$lookup of a concept of a code system loaded in the request's workspace: its parents and children are its loaded
    rows' ($cascade's step, core.fhir.hierarchy), each read from the resource, in the order it defines them."""

    def __init__(self, provider, concept, asked, row, version):  # pylint: disable=too-many-arguments
        super().__init__(provider, concept, asked)
        self.row, self.version = row, version

    def parents(self):
        return self.read(related(self.row, self.version, 'parent_concepts'))

    def children(self):
        return self.read(related(self.row, self.version, 'child_concepts'))

    def read(self, rows):
        found = [self.provider.locate(row.mnemonic) for row in rows]
        order = {node: index for index, node in enumerate(self.provider.nodes)}
        return sorted((concept for concept in found if concept is not None), key=order.get)


def lookup(parameters, context):
    """$lookup's output parameters, or a StoredRepository for a code system OCL stores. The request's workspace is open
    while the concept is found and read."""
    code, system, version = asked_concept(parameters)
    if not code:
        raise messages.issue('error', 'required', 'invalid-data', 'lookup_no_code', expression='code', http_status=400)
    if not system:
        raise messages.issue('error', 'required', 'invalid-data', 'lookup_no_system', expression='system',
                             http_status=400)
    with request_workspace(context, parameters, context.stored.resolver) as workspace:
        resolution = code_system_resolution(context, workspace, system, version)
        if resolution.row is not None:  # stored: the stored path answers, reading its hierarchy as the API does
            return StoredRepository(resolution.row, system, resolution.version)
        source_version = getattr(resolution, 'source_version', None)
        require_applied(workspace, [source_version] if source_version is not None else [])
        if resolution.provider is None:
            raise resolution.issue(expression='system', status=404)
        provider = resolution.provider
        row = Readers.locate_carried(resolution.source_version, provider, code)
        concept = provider.locate(row.mnemonic) if row is not None else None
        reserved = provider.reserved(code) if concept is None else None
        asked = parameters.texts('property') if 'property' in parameters else None
        if reserved is not None:  # a code in a reserved code space that no concept defines: no hierarchy
            return Lookup(provider, reserved, asked).answer(code, context.params.working_languages())
        if concept is None:
            found_version = provider.version()
            raise messages.issue(
                'error', 'code-invalid', 'invalid-code',
                'Unknown_Code_in_Version' if found_version else 'Unknown_Code_in', expression='code', http_status=404,
                code=code, system=provider.system(), **({'version': found_version} if found_version else {}))
        return LoadedLookup(provider, concept, asked, row, resolution.source_version).answer(
            code, context.params.working_languages())
