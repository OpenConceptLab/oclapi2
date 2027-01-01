"""
Concept properties and filters in FHIR's shape, ported from what the OCL API already holds
(OpenConceptLab/ocl_issues#2262): a source version's `properties` are its CodeSystem.property, its `filters` its
CodeSystem.filter, and each concept's values its CodeSystem.concept.property and $lookup's property outputs.

- Declarations: the source version's own (code, uri, description, type), then OCL's: conceptclass and datatype (OCL's
  own lists), and inactive (boolean) and status (code), the standard concept properties; each unless the source
  declares a property of that code itself. A supplement's concepts carry only inactive, so it declares only that.
- Values (property_values): a concept's value of a property its source declares is the one the API reads
  (Concept.get_property_value: its extra of that code, a dict's `value`; for a concept class or datatype property
  without one, its own), as the declared type's value[x]. A value that can't be read as that type is left out; a list
  gives one value per item.
- Standard properties (http://hl7.org/fhir/concept-properties): a declaration means one when its uri is that
  property's, whatever its code, or when it has no uri and the standard code (the IG's rule). Its value is then what
  OCL itself records: retired for inactive (as a CodeSystem write sets it); for status, retired, else a status the
  concept's extras give (deprecated), else active; for parent and child the hierarchy, which $lookup reads
  (core.fhir.hierarchy) and a CodeSystem read leaves out. A read lists inactive and status only for a retired
  concept, and a status other than active.
- Filters: OCL stores them in FHIR's shape (code, description, operator, value). R4 has no child-of or
  descendent-leaf operator, so those are left out, and a filter left without an operator with them.
"""
import math
import re

from django.conf import settings
from pydash import get

from core.common.fhir_helpers import language_key
from core.concepts.models import in_order
from core.fhir.ops.concepts import display_of, fhir_code

CONCEPT_PROPERTIES = 'http://hl7.org/fhir/concept-properties'
# the standard properties OCL records itself, with their types
STANDARD_TYPES = {'inactive': 'boolean', 'status': 'code', 'parent': 'code', 'child': 'code'}
VALUE_KEYS = {
    'code': 'valueCode', 'Coding': 'valueCoding', 'string': 'valueString', 'integer': 'valueInteger',
    'boolean': 'valueBoolean', 'dateTime': 'valueDateTime', 'decimal': 'valueDecimal'}
R4_FILTER_OPERATORS = ('=', 'is-a', 'descendent-of', 'is-not-a', 'regex', 'in', 'not-in', 'generalizes', 'exists')
CODE = re.compile(r'[^\s]+( [^\s]+)*')
INTEGER = re.compile(r'-?[0-9]+')
DECIMAL = re.compile(r'-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?')
DATE_TIME = re.compile(
    r'([0-9]([0-9]([0-9][1-9]|[1-9]0)|[1-9]00)|[1-9]000)(-(0[1-9]|1[0-2])(-(0[1-9]|[1-2][0-9]|3[0-1])'
    r'(T([01][0-9]|2[0-3]):[0-5][0-9]:([0-5][0-9]|60)(\.[0-9]+)?(Z|(\+|-)((0[0-9]|1[0-3]):[0-5][0-9]|14:00)))?)?)?')
RELATIONS = {'parent': 'parent_concepts', 'child': 'child_concepts'}
INTEGER_RANGE = range(-2 ** 31, 2 ** 31)


def standard(code, description):
    return {'code': code, 'uri': f'{CONCEPT_PROPERTIES}#{code}', 'description': description,
            'type': STANDARD_TYPES[code]}


def ocl_declarations(supplement=False):
    """The properties OCL declares for every code system: its concept class and datatype, inactive and status."""
    inactive = standard('inactive', 'True if the concept is not considered active.')
    if supplement:
        return [inactive]
    return [
        {'code': 'conceptclass', 'uri': settings.API_BASE_URL + '/orgs/OCL/sources/Classes/concepts',
         'description': 'Standard list of concept classes.', 'type': 'string'},
        {'code': 'datatype', 'uri': settings.API_BASE_URL + '/orgs/OCL/sources/Datatypes/concepts',
         'description': 'Standard list of concept datatypes.', 'type': 'string'},
        inactive,
        standard('status', "The concept's status: active, or retired."),
    ]


def declarations(version):
    """
    CodeSystem.property: the source version's own declarations, then OCL's whose code it doesn't declare, and whose
    standard property it doesn't declare under another code. A declaration that means a standard property has that
    property's type, which its values are.
    """
    own = [{**item, 'type': STANDARD_TYPES[standard_meaning(item)]} if standard_meaning(item) else item
           for item in version.properties or []]
    codes, meanings = {item.get('code') for item in own}, {standard_meaning(item) for item in own} - {None}
    return own + [item for item in ocl_declarations(version.is_supplement)
                  if item['code'] not in codes and standard_meaning(item) not in meanings]


def standard_meaning(declaration):
    """The standard property a declaration means (its uri's, or its code without a uri), else None."""
    uri, code = declaration.get('uri'), declaration.get('code')
    if uri:
        prefix, _, name = uri.partition('#')
        return name if prefix == CONCEPT_PROPERTIES and name in STANDARD_TYPES else None
    return code if code in STANDARD_TYPES else None


def as_type(value, type_):  # pylint: disable=too-many-return-statements,too-many-branches
    """A value as the FHIR type's value, or None when it can't be read as that type."""
    if isinstance(value, bool):
        if type_ == 'boolean':
            return value
        return ('true' if value else 'false') if type_ in ('string', 'code') else None
    if type_ == 'boolean':
        text = str(value).strip().lower() if isinstance(value, (str, int)) else None
        return True if text in ('true', '1') else False if text in ('false', '0') else None
    if type_ == 'integer':
        if isinstance(value, float):
            value = int(value) if value.is_integer() else None
        elif isinstance(value, str):
            value = int(value) if INTEGER.fullmatch(value.strip()) else None
        return value if isinstance(value, int) and value in INTEGER_RANGE else None
    if type_ == 'decimal':
        if isinstance(value, str):
            value = float(value) if DECIMAL.fullmatch(value.strip()) else None
        return value if isinstance(value, (int, float)) and math.isfinite(value) else None
    if type_ == 'Coding':
        if isinstance(value, dict):
            coding = {key: value[key] for key in ('system', 'version', 'code', 'display')
                      if isinstance(value.get(key), str) and value[key]}
            return coding if coding.get('code') else None
        value = as_type(value, 'code')
        return {'code': value} if value else None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    if type_ == 'string':
        return value if value.strip() else None
    if type_ == 'code':
        return value if CODE.fullmatch(value) else None
    if type_ == 'dateTime':
        return value if DATE_TIME.fullmatch(value) else None
    return None


def typed_values(code, type_, value):
    """{code, value[x]} for each value (one per item of a list) that reads as the type."""
    key = VALUE_KEYS.get(type_ or 'string')
    if key is None:
        return []
    values = value if isinstance(value, list) else [value]
    return [{'code': code, key: typed} for typed in (as_type(item, type_ or 'string') for item in values)
            if typed is not None]


def recorded_value(concept, meaning, code=None):
    """
    What OCL itself records of a standard property, but the hierarchy: for inactive, retired, which a CodeSystem write
    sets from it, so a read written back keeps it; for status, retired, else what the concept's extras give under
    `code`, the source's own status property (deprecated, say), else active.
    """
    if meaning == 'inactive':
        return bool(concept.retired)
    if concept.retired:
        return 'retired'
    stored = as_type(concept.get_property_value(code), 'code') if code else None
    return stored or 'active'


def hierarchy_values(code, concepts, language=None):
    """A parent or child property's values: each related concept's code, with its display (in the language asked for,
    when it has a name in it) as the description."""
    return [{'code': code, 'valueCode': fhir_code(related.mnemonic), 'description': display_of(related, language)}
            for related in concepts]


def property_values(concept, version, codes=None, related=None, language=None):
    """
    The concept's values of the properties its code system version declares (declarations), in their order: all, or
    those whose code is in `codes`. A standard property's value is what OCL records: inactive and status, and with
    `related` (core.fhir.hierarchy.related, for a concept and a relation) its parents and children, under their
    standard codes when no declaration has those codes; without `related`, inactive and status only when they aren't
    false and active, and no parents or children, as a CodeSystem read lists them. `language` is the one their
    displays are asked for in.
    """
    declared = declarations(version)
    values, meanings, own = [], set(), {item.get('code') for item in version.properties or []}
    for declaration in declared:
        code = declaration.get('code')
        if not code or (codes is not None and code not in codes):
            continue
        meaning = standard_meaning(declaration)
        meanings.add(meaning)
        if meaning in RELATIONS:
            values += hierarchy_values(
                code, related(concept, version, RELATIONS[meaning]), language) if related else []
        elif meaning:
            value = recorded_value(concept, meaning, code if code in own else None)
            if related or value not in (False, 'active'):
                values += typed_values(code, STANDARD_TYPES[meaning], value)
        else:
            values += typed_values(code, declaration.get('type'), concept.get_property_value(code))
    claimed = {declaration.get('code') for declaration in declared}
    for meaning, relation in RELATIONS.items() if related else ():
        if meaning not in meanings and meaning not in claimed and (codes is None or meaning in codes):
            values += hierarchy_values(meaning, related(concept, version, relation), language)
    return values


def definition_of(concept, *languages):
    """
    The concept's definition: its first description that isn't retired in the default locale, as a CodeSystem read
    gives it. With languages ($lookup: the display language, its code system's), the first in the first of them it
    has, else in the default locale, else in any.
    """
    descriptions = [description for description in in_order(concept.descriptions) if not description.retired]
    keys = [language_key(language) for language in languages if language] + [language_key(settings.DEFAULT_LOCALE)]
    for key in keys:
        found = [description.name for description in descriptions if language_key(description.locale) == key]
        if found:
            return found[0]
    return descriptions[0].name if languages and descriptions else None


def code_system_filters(filters):
    """CodeSystem.filter in R4: each stored filter with the operators R4 defines, a filter with none left out."""
    result = []
    for item in filters or []:
        operators = [operator for operator in get(item, 'operator') or [] if operator in R4_FILTER_OPERATORS]
        if operators and item.get('code') and item.get('value'):
            result.append({'code': item['code'], **({'description': item['description']} if item.get(
                'description') else {}), 'operator': operators, 'value': item['value']})
    return result
