"""
The FHIR R4 wire form of the version-neutral (R5-shaped) answers core.fhir.ops build, as R4 Parameters resources.

- $lookup: R4's outputs in R4's order (name, version, display, designation, property), with code, system, abstract and
  definition after display, as the terminology ecosystem IG's test cases expect them. inactive is a property; a
  parent's or child's display is its description.
- $subsumes: the outcome.
- $validate-code: result first, then message, display, code, system, version, inactive, the unknown system, and the
  issues as an OperationOutcome.
- $translate: result, message, and each match's equivalence (a ConceptMap relationship as R4's equivalence), concept
  and source, the match carrying its OCL map type in OCL's map-type extension (MAP_TYPE_EXTENSION), as a ConceptMap
  read's group targets do.
- $lookup and $translate answered by the engine (core.fhir.engine) are its output parameters, $translate's written as
  R4 by core.fhir.engine.translate.as_r4.
- $expand: the stored expansion of a value set version (expansion_value_set), or the engine's expansion of a value set
  the request carries (engine_value_set), its R5 elements as the IG's cross-version extensions (core.fhir.engine.r4).
"""
from core.concept_maps.constants import (
    EQUIVALENT, MAP_TYPE_EXTENSION, NOT_RELATED_TO, RELATED_TO, SOURCE_IS_BROADER, SOURCE_IS_NARROWER)
from core.fhir.constants import FHIR_RELEASE
from core.fhir.engine.r4 import value_set_r4
from core.fhir.engine.translate import as_r4
from core.fhir.xml import prune

# R5 relationship -> R4 equivalence, as HL7's R4/R5 ConceptMap conversion maps them: the target is wider than a source
# that is narrower than it; not-related-to is disjoint
EQUIVALENCES = {
    EQUIVALENT: 'equivalent',
    RELATED_TO: 'relatedto',
    SOURCE_IS_NARROWER: 'wider',
    SOURCE_IS_BROADER: 'narrower',
    NOT_RELATED_TO: 'disjoint',
}


def parameter(name, value_type, value):
    return {'name': name, value_type: value}


def parameters(items):
    """A Parameters resource of (name, value type, value) items, leaving out those without a value."""
    return {'resourceType': 'Parameters', 'parameter': [
        item if isinstance(item, dict) else parameter(*item) for item in items
        if isinstance(item, dict) or item[2] is not None]}


def part_parameter(name, parts):
    return {'name': name, 'part': [parameter(*part) for part in parts if part[2] is not None]}


# The metadata (core.fhir.capabilities) in R4: the service, what the CapabilityStatement instantiates (FHIR's
# terminology server and SVCM 1.5.1's Terminology Repository), the definitions of the operations and search
# parameters it lists, its features (as application-feature extensions) and its security services
SERVICE_NAME, SERVICE_TITLE = 'OCLTerminologyService', 'Open Concept Lab FHIR terminology service'
PUBLISHER = 'Open Concept Lab'
TERMINOLOGY_SERVER = 'http://hl7.org/fhir/CapabilityStatement/terminology-server'
SVCM_TERMINOLOGY_REPOSITORY = (
    'https://profiles.ihe.net/ITI/SVCM/CapabilityStatement/IHE.SVCM.TerminologyRepository|1.5.1')
APPLICATION_FEATURE = 'http://hl7.org/fhir/uv/application-feature/StructureDefinition/feature'
SECURITY_SERVICES = {
    'OAuth': {'coding': [{'system': 'http://terminology.hl7.org/CodeSystem/restful-security-service',
                          'code': 'OAuth', 'display': 'OAuth'}],
              'text': 'OpenID Connect access token from OCL single sign-on: Authorization: Bearer <token>'},
    'token': {'text': 'OCL API token: Authorization: Token <token>'},
}
OPERATION_DEFINITION = 'http://hl7.org/fhir/OperationDefinition/'
SYSTEM_OPERATION_DEFINITIONS = {'versions': 'CapabilityStatement-versions'}
SEARCH_PARAMETER = 'http://hl7.org/fhir/SearchParameter/'
SEARCH_PARAMETER_TYPES = {
    '_id': 'token', '_lastUpdated': 'date', 'url': 'uri', 'version': 'token', 'status': 'token', 'identifier': 'token',
    'name': 'string', 'title': 'string', 'description': 'string', 'publisher': 'string', 'system': 'uri',
    'code': 'token', 'language': 'token', 'supplements': 'reference', 'content-mode': 'token', 'reference': 'uri',
    'source-system': 'uri', 'source-uri': 'reference', 'target-system': 'uri', 'target-uri': 'reference'}
# R4 defines these once for every resource, or for every conformance resource; the others per resource type
SHARED_SEARCH_PARAMETERS = {
    '_id': 'Resource-id', '_lastUpdated': 'Resource-lastUpdated',
    **{name: f'conformance-{name}' for name in (
        'url', 'version', 'status', 'identifier', 'name', 'title', 'description', 'publisher')}}
# The search parameters OCL reads otherwise than R4 defines them, and how (core.fhir.search's mapped)
SEARCH_PARAMETER_DOCUMENTATION = {
    ('ConceptMap', f'{side}-uri'): (
        f'Read as `{side}-system`: OCL keeps no {side} value set on a ConceptMap, so this matches the system of a '
        f"group's {side}, not a value set.") for side in ('source', 'target')}


def search_parameter(resource_type, name):
    """A search parameter as a CapabilityStatement lists it: its name, R4 definition and type, and how OCL reads it
    when that isn't as R4 defines it."""
    definition = SHARED_SEARCH_PARAMETERS.get(name, f'{resource_type}-{name}')
    documentation = SEARCH_PARAMETER_DOCUMENTATION.get((resource_type, name))
    return {'name': name, 'definition': SEARCH_PARAMETER + definition, 'type': SEARCH_PARAMETER_TYPES[name],
            **({'documentation': documentation} if documentation else {})}


def operation(name, resource_type=None):
    """An operation as a CapabilityStatement lists it: its name and R4 OperationDefinition."""
    definition = f'{resource_type}-{name}' if resource_type else SYSTEM_OPERATION_DEFINITIONS[name]
    return {'name': name, 'definition': OPERATION_DEFINITION + definition}


def feature(definition, value):
    """An application-feature extension: a feature's definition and its value (a boolean, else a code)."""
    return {'url': APPLICATION_FEATURE, 'extension': [
        {'url': 'definition', 'valueCanonical': definition},
        {'url': 'value', 'valueBoolean' if isinstance(value, bool) else 'valueCode': value}]}


def described(resource_type, metadata, extensions=()):
    """What a CapabilityStatement and a TerminologyCapabilities both say of the service, in R4's element order."""
    return {
        'resourceType': resource_type, **({'extension': list(extensions)} if extensions else {}),
        'url': metadata['statement'], 'version': metadata['version'],
        'name': SERVICE_NAME, 'title': SERVICE_TITLE, 'status': 'active',
        'date': metadata['date'], 'publisher': PUBLISHER, 'kind': 'instance', 'software': metadata['software'],
        'implementation': {'description': SERVICE_TITLE, 'url': metadata['url']},
    }


def capability_statement(statement):
    """
    The CapabilityStatement (core.fhir.capabilities.capability_statement) in R4: fhirVersion 4.0.1, a terminology
    server and SVCM's Terminology Repository.
    """
    resource = described('CapabilityStatement', statement, (feature(*item) for item in statement['features']))
    software, implementation = resource.pop('software'), resource.pop('implementation')
    rest = {'mode': 'server', 'security': {
        'cors': statement['security']['cors'],
        'service': [SECURITY_SERVICES[service] for service in statement['security']['services']]}, 'resource': [{
        'type': item['type'],
        'interaction': [{'code': code} for code in item['interactions']],
        'searchParam': [search_parameter(item['type'], name) for name in item['search_parameters']],
        'operation': [operation(name, item['type']) for name in item['operations']],
    } for item in statement['resources']], 'operation': [operation(name) for name in statement['operations']]}
    return {
        **resource, 'instantiates': [TERMINOLOGY_SERVER, SVCM_TERMINOLOGY_REPOSITORY], 'software': software,
        'implementation': implementation, 'fhirVersion': FHIR_RELEASE, 'format': statement['formats'],
        'rest': [prune(rest)],
    }


def terminology_capabilities(capabilities):
    """
    The TerminologyCapabilities (core.fhir.capabilities.terminology_capabilities) in R4: each code system's versions,
    the default one marked isDefault, then the blocks of the operations routed.
    """
    return prune({
        **described('TerminologyCapabilities', capabilities),
        'codeSystem': [{'uri': item['url'], 'version': [
            {'code': version, **({'isDefault': True} if version == item['default'] else {})}
            for version in item['versions']]} for item in capabilities['code_systems']],
        **{block: capabilities[block] for block in ('expansion', 'translation') if block in capabilities},
    })


def versions_parameters(answer):
    """$versions' answer (core.fhir.capabilities.versions) as R4 Parameters: each version, then the default."""
    return parameters([*(('version', 'valueCode', version) for version in answer['versions']),
                       ('default', 'valueCode', answer['default'])])


def property_part(value):
    """A concept property value ({code, value[x], description}) as $lookup's property parts."""
    value_type = next(key for key in value if key.startswith('value'))
    return part_parameter('property', [
        ('code', 'valueCode', value['code']), ('value', value_type, value[value_type]),
        ('description', 'valueString', value.get('description'))])


def lookup_parameters(answer):
    """$lookup's answer (core.fhir.ops.lookup) as R4 Parameters; the engine's is its output parameters already."""
    if 'parameters' in answer:
        return parameters(answer['parameters'])
    return parameters([
        ('name', 'valueString', answer['name']),
        ('version', 'valueString', answer['version']),
        ('display', 'valueString', answer['display']),
        ('code', 'valueCode', answer['code']),
        ('system', 'valueUri', answer['system']),
        ('abstract', 'valueBoolean', answer['abstract']),
        ('definition', 'valueString', answer['definition']),
        *(part_parameter('designation', [
            ('language', 'valueCode', designation['language']),
            ('use', 'valueCoding', designation['use']),
            ('value', 'valueString', designation['value'])]) for designation in answer['designations']),
        *(property_part(value) for value in answer['properties']),
    ])


def subsumes_parameters(answer):
    """$subsumes' answer (core.fhir.ops.subsumes) as R4 Parameters: the outcome."""
    return parameters([('outcome', 'valueCode', answer['outcome'])])


def validate_code_parameters(answer):
    """
    $validate-code's answer (core.fhir.ops.validate_code) as R4 Parameters. The engine's (core.fhir.engine) is its
    output parameters already, in the form R4 and R5 share.
    """
    if 'parameters' in answer:
        return parameters(answer['parameters'])
    unknown_name, unknown_system = answer.get('unknown') or (None, None)
    issues = answer['issues']
    return parameters([
        ('result', 'valueBoolean', answer['result']),
        ('message', 'valueString', answer['message']),
        ('display', 'valueString', answer.get('display')),
        ('code', 'valueCode', answer['code']),
        ('system', 'valueUri', answer['system']),
        ('version', 'valueString', answer.get('version')),
        ('inactive', 'valueBoolean', answer.get('inactive')),
        (unknown_name, 'valueCanonical', unknown_system),
        ('issues', 'resource', {'resourceType': 'OperationOutcome', 'issue': issues} if issues else None),
    ])


def batch_validate_parameters(answer):
    """$batch-validate-code's answer (core.fhir.ops.batch_validate) as R4 Parameters: one validation per entry, in
    order, each its $validate-code Parameters or its OperationOutcome."""
    return {'resourceType': 'Parameters', 'parameter': [
        {'name': 'validation',
         'resource': validate_code_parameters(item['answer']) if 'answer' in item else item['outcome']}
        for item in answer['validations']]}


def equivalence(relationship_code):
    """A relationship's R4 equivalence."""
    return EQUIVALENCES[relationship_code]


def map_type_extensions(map_type):
    """
    An element's extensions carrying an OCL map type exactly as stored, beside the equivalence it reads as: OCL's
    map-type extension, or none for a mapping with no map type (FHIR has no empty string).
    """
    return [{'url': MAP_TYPE_EXTENSION, 'valueString': map_type}] if map_type and map_type.strip() else []


def with_map_type(map_type, element):
    """The element with its OCL map type's extension first, as FHIR JSON lists an element's extensions."""
    extensions = map_type_extensions(map_type)
    return {'extension': extensions, **element} if extensions else element


def concept_map_groups(groups):
    """
    ConceptMap groups (core.fhir.ops.translate.concept_map_groups) in R4, each relationship as an equivalence and each
    target's map type in OCL's map-type extension.
    """
    return [{**group, 'element': [{**element, 'target': [
        with_map_type(target['map_type'], {'code': target['code'], 'equivalence': equivalence(target['relationship'])})
        for target in element['target']]} for element in group['element']]} for group in groups]


def translate_parameters(answer):
    """$translate's answer (core.fhir.ops.translate) as R4 Parameters: result, message, and each match's parts, with
    its map type's extension; the engine's in R4 (as_r4)."""
    if 'parameters' in answer:
        return parameters(as_r4(answer['parameters']))
    items = [{'name': 'result', 'valueBoolean': answer['result']}]
    if answer.get('message'):
        items.append({'name': 'message', 'valueString': answer['message']})
    for match in answer['matches']:
        items.append(with_map_type(match['map_type'], {'name': 'match', 'part': [
            {'name': 'equivalence', 'valueCode': equivalence(match['relationship'])},
            {'name': 'concept', 'valueCoding': match['concept']},
            {'name': 'source', 'valueUri': match['source']},
        ]}))
    return {'resourceType': 'Parameters', 'parameter': items}


def expansion_value_set(resource, answer):
    """
    $expand's answer (core.fhir.ops.expand) as an R4 ValueSet: `resource`, the value set version as a read shows it
    without its compose, with the expansion: the stored expansion's identifier and timestamp, total, offset, the inputs
    echoed and each used-codesystem, then the page of members.
    """
    def present(items):
        return {key: value for key, value in items if value not in (None, [])}

    expansion = {
        'identifier': answer['identifier'],
        'timestamp': answer['timestamp'],
        'total': answer['total'],
        'offset': answer['offset'],
        'parameter': [parameter(*item) for item in answer['parameters']] + [
            parameter('used-codesystem', 'valueUri', system) for system in answer['used']],
        'contains': [present((
            ('extension', member.get('extension')),
            ('system', member['system']), ('version', member['version']), ('code', member['code']),
            ('display', member['display']), ('inactive', member['inactive']),
            ('designation', [present(designation.items()) for designation in member['designations'] or []]),
        )) for member in answer['contains']],
    }
    return {**resource, 'expansion': present(expansion.items())}


def engine_value_set(value_set):
    """The engine's $expand answer (core.fhir.engine.expand: an R5-shaped ValueSet) as an R4 ValueSet."""
    return value_set_r4(value_set)
