"""
The engine's R5-shaped answers written as FHIR R4: each R5 element R4 has no place for goes into the cross-version
extension HL7 defines for it (the IG's r4.md), so an R4 client, and the IG's test runner, read
it back as R5. Pure: FHIR JSON in, FHIR JSON out; the answer given is not changed.

- ValueSet: versionAlgorithm[x] (extension-CanonicalResource.versionAlgorithm); compose.property
  (extension-ValueSet.compose.property); a filter op R4 doesn't have (child-of, descendent-leaf: its _op's
  extension-ValueSet.compose.include.filter.op); designation.additionalUse (in the compose and the expansion);
  expansion.property (extension-ValueSet.expansion.property: code, uri); and each contains.property, however deep
  (extension-ValueSet.expansion.contains.property: code, value). A contained ValueSet likewise.
"""
from core.fhir.engine.resources import EXT_COMPOSE_PROPERTY, EXT_FILTER_OP, EXT_VERSION_ALGORITHM

EXT_EXPANSION_PROPERTY = 'http://hl7.org/fhir/5.0/StructureDefinition/extension-ValueSet.expansion.property'
EXT_CONTAINS_PROPERTY = 'http://hl7.org/fhir/5.0/StructureDefinition/extension-ValueSet.expansion.contains.property'
EXT_ADDITIONAL_USE = ('http://hl7.org/fhir/5.0/StructureDefinition/'
                      'extension-ValueSet.compose.include.concept.designation.additionalUse')
R5_FILTER_OPS = ('child-of', 'descendent-leaf')


def with_extensions(element, extensions):
    """A copy of element with these extensions after its own."""
    result = dict(element)
    if extensions:
        result['extension'] = [*(element.get('extension') or []), *extensions]
    return result


def value_of(element):
    """(the value[x] key, its value) of an element, or (None, None)."""
    return next(((key, value) for key, value in element.items() if key.startswith('value')), (None, None))


def designation_r4(designation):
    if 'additionalUse' not in designation:
        return designation
    result = with_extensions(designation, [
        {'url': EXT_ADDITIONAL_USE, 'valueCoding': use} for use in designation.get('additionalUse') or []])
    result.pop('additionalUse')
    return result


def filter_r4(item):
    if item.get('op') not in R5_FILTER_OPS:
        return item
    result = dict(item)
    primitive = dict(result.get('_op') or {})
    primitive['extension'] = [*(primitive.get('extension') or []), {'url': EXT_FILTER_OP, 'valueCode': result['op']}]
    result['_op'] = primitive
    result.pop('op')
    return result


def concept_set_r4(concept_set):
    result = dict(concept_set)
    if concept_set.get('filter'):
        result['filter'] = [filter_r4(item) for item in concept_set['filter']]
    if concept_set.get('concept'):
        result['concept'] = [
            {**concept, 'designation': [designation_r4(item) for item in concept['designation']]}
            if concept.get('designation') else concept for concept in concept_set['concept']]
    return result


def compose_r4(compose):
    result = with_extensions(compose, [
        {'url': EXT_COMPOSE_PROPERTY, 'valueCode': code} for code in compose.get('property') or []])
    result.pop('property', None)
    for role in ('include', 'exclude'):
        if compose.get(role):
            result[role] = [concept_set_r4(item) for item in compose[role]]
    return result


def contains_r4(entry):
    """One expansion.contains (and those under it) in R4: its properties as extensions."""
    extensions = []
    for item in entry.get('property') or []:
        key, value = value_of(item)
        parts = [{'url': 'code', 'valueCode': item.get('code')}]
        if key:
            parts.append({'url': 'value', key: value})
        extensions.append({'url': EXT_CONTAINS_PROPERTY, 'extension': parts})
    result = with_extensions(entry, extensions)
    result.pop('property', None)
    if entry.get('designation'):
        result['designation'] = [designation_r4(item) for item in entry['designation']]
    if entry.get('contains'):
        result['contains'] = [contains_r4(child) for child in entry['contains']]
    return result


def expansion_r4(expansion):
    extensions = []
    for item in expansion.get('property') or []:
        parts = [{'url': 'code', 'valueCode': item.get('code')}]
        if item.get('uri'):
            parts.append({'url': 'uri', 'valueUri': item['uri']})
        extensions.append({'url': EXT_EXPANSION_PROPERTY, 'extension': parts})
    result = with_extensions(expansion, extensions)
    result.pop('property', None)
    if expansion.get('contains'):
        result['contains'] = [contains_r4(entry) for entry in expansion['contains']]
    return result


def value_set_r4(value_set):
    """An R5-shaped ValueSet (an engine $expand answer) as R4."""
    extensions = []
    for key in ('versionAlgorithmString', 'versionAlgorithmCoding'):
        if key in value_set:
            extensions.append({'url': EXT_VERSION_ALGORITHM, f'value{key[16:]}': value_set[key]})
    result = with_extensions(value_set, extensions)
    for key in ('versionAlgorithmString', 'versionAlgorithmCoding'):
        result.pop(key, None)
    if value_set.get('compose'):
        result['compose'] = compose_r4(value_set['compose'])
    if value_set.get('expansion'):
        result['expansion'] = expansion_r4(value_set['expansion'])
    if value_set.get('contained'):
        result['contained'] = [value_set_r4(item) if isinstance(item, dict) and item.get('resourceType') == 'ValueSet'
                               else item for item in value_set['contained']]
    return result
