"""
A ValueSet's compose as OCL reads it: what makes a compose invalid before anything is turned into references
(compose_errors, as a ValueSet write refuses it; the FHIR layer checks a carried value set's includes and excludes with
the same problems, item_problems), and what OCL keeps of each listed code beyond its code and display
(concept_details).
"""
from collections import namedtuple

from pydash import get

# what OCL keeps of a listed code (include.concept) besides its code and display (CollectionReference.concept_details)
CONCEPT_DETAILS = ('designation', 'extension')


# The kinds of problem that make a compose unusable as written (Problem.kind)
SHAPE, MODIFIER, NO_SYSTEM, CODES_AND_FILTERS, NO_CODE, NO_VALUE = (
    'shape', 'modifier', 'no-system', 'codes-and-filters', 'no-code', 'no-value')


class Problem(namedtuple('Problem', 'kind path message values')):
    """
    One reason part of a compose can't be used as written: its kind, where it is (path), the message a ValueSet write
    refuses it with, and its values (a modifier extension's url; a filter's property and op). A ValueSet write lists
    their messages (compose_errors); the FHIR layer's check of a carried value set's definition raises the IG's issue
    for one (core.fhir.engine.definition.check_definition): one check for both.
    """


def compose_errors(compose):
    """
    Why a compose can't be used as written, as messages that name where: an element that isn't the object or list
    FHIR makes it; a modifier extension, which changes what an element means and which OCL doesn't know (on the
    compose, an include or exclude, a listed code, its designations or a filter); a filter with no value; codes or
    filters with no code system (FHIR R4's vsd-2: what they select from is undefined); codes and filters together
    (vsd-3); no include (FHIR R4 makes compose.include 1..*); an include or exclude that names neither a code system
    nor a value set (vsd-1); an inactive that isn't a boolean.
    """
    return [problem.message for problem in compose_problems(compose)]


def compose_problems(compose):
    """compose_errors' problems (Problem), in the order it lists them"""
    if not isinstance(compose, dict):
        return [Problem(SHAPE, 'compose', 'compose: it must be an object.', {})]
    problems = modifier_problems('compose', compose) + own_problems(compose)
    for element in ('include', 'exclude'):
        items = compose.get(element) or []
        if not isinstance(items, list):
            problems.append(Problem(SHAPE, f'compose.{element}', f'compose.{element}: it must be a list.', {}))
            continue
        for index, item in enumerate(items):
            problems += item_problems(f'compose.{element}[{index}]', item)
    return problems


def own_problems(compose):
    """The compose's own: an inactive that isn't a boolean; no include (none, null or empty), or an include or exclude
    that names neither a code system nor a value set (FHIR R4's vsd-1), which would select nothing. A ValueSet write's
    only: a carried value set's definition is checked item by item (item_problems)"""
    problems = []
    if 'inactive' in compose and not isinstance(compose['inactive'], bool):
        problems.append(Problem(SHAPE, 'compose.inactive', 'compose.inactive: it must be a boolean.', {}))
    includes = compose.get('include')
    if not includes:
        problems.append(Problem(
            SHAPE, 'compose.include', 'compose.include: a compose includes at least one code system or value set.', {}))
    for element in ('include', 'exclude'):
        items = compose.get(element)
        for index, item in enumerate(items if isinstance(items, list) else []):
            if isinstance(item, dict) and not item.get('system') and not item.get('valueSet'):
                path = f'compose.{element}[{index}]'
                problems.append(Problem(
                    SHAPE, path, f'{path}: it names a code system (system) or value sets (valueSet).', {}))
    return problems


def item_problems(path, item):
    """The problems of one include or exclude (at `path`), in the order compose_errors lists them: its own modifier
    extensions, codes or filters with no code system, the modifier extensions of the listed codes, designations and
    filters it can read and those filters with no value, whatever the shape of the rest, then the shape of what it
    lists, and codes and filters together"""
    if not isinstance(item, dict):
        return [Problem(SHAPE, path, f'{path}: it must be an object.', {})]
    problems = modifier_problems(path, item)
    if (item.get('concept') or item.get('filter')) and not item.get('system'):  # whatever their shape
        problems.append(Problem(
            NO_SYSTEM, path, f'{path}: codes and filters need the code system they come from (system).', {}))
    concepts = item.get('concept') if isinstance(item.get('concept'), list) else []
    filters = item.get('filter') if isinstance(item.get('filter'), list) else []
    for position, concept in enumerate(concepts):
        if isinstance(concept, dict):
            problems += modifier_problems(f'{path}.concept[{position}]', concept)
            designations = concept.get('designation') if isinstance(concept.get('designation'), list) else []
            for which, designation in enumerate(designations):
                problems += modifier_problems(f'{path}.concept[{position}].designation[{which}]', designation)
    for position, entry in enumerate(filters):
        problems += modifier_problems(f'{path}.filter[{position}]', entry)
        if isinstance(entry, dict) and get(entry, 'value') in (None, ''):
            where = f'{path}.filter[{position}]'
            prop, operator = get(entry, 'property'), get(entry, 'op')
            problems.append(Problem(NO_VALUE, where, f"{where}: the filter on '{prop}' ({operator}) has no value.",
                                    {'property': prop, 'op': operator}))
    shape = shape_problems(path, item)
    if shape:
        return problems + shape
    if concepts and filters:  # FHIR R4's vsd-3
        problems.append(Problem(CODES_AND_FILTERS, path, f'{path}: it lists codes or has filters, not both.', {}))
    return problems


def shape_problems(path, item):
    """An include's or exclude's lists that aren't lists, or whose entries aren't what FHIR makes them"""
    problems = []
    for key, entries_are in (('concept', dict), ('filter', dict), ('valueSet', str)):
        if key not in item:
            continue
        entries = item[key]
        if not isinstance(entries, list) or not all(isinstance(entry, entries_are) for entry in entries):
            problems.append(Problem(SHAPE, f'{path}.{key}', f"{path}.{key}: it must be a list of "
                                    f"{'objects' if entries_are is dict else 'strings'}.", {}))
            continue
        if key == 'concept':
            for position, concept in enumerate(entries):
                if not isinstance(concept.get('code'), str) or not concept['code'].strip():
                    problems.append(Problem(NO_CODE, f'{path}.concept[{position}]',
                                            f'{path}.concept[{position}]: a listed code needs its code.', {}))
                designations = concept.get('designation') or []
                if not isinstance(designations, list) or not all(isinstance(entry, dict) for entry in designations):
                    problems.append(Problem(SHAPE, f'{path}.concept[{position}].designation',
                                            f'{path}.concept[{position}].designation: it must be a list of objects.',
                                            {}))
    return problems


def modifier_errors(path, element):
    """An element's modifier extensions, each refused; a modifierExtension that isn't a list of objects, refused"""
    return [problem.message for problem in modifier_problems(path, element)]


def modifier_problems(path, element):
    """modifier_errors' problems (Problem)"""
    modifiers = element.get('modifierExtension') if isinstance(element, dict) else None
    if modifiers is None:
        return []
    if not isinstance(modifiers, list) or not all(isinstance(modifier, dict) for modifier in modifiers):
        return [Problem(SHAPE, f'{path}.modifierExtension', f'{path}.modifierExtension: it must be a list of objects.',
                        {})]
    return [Problem(
        MODIFIER, path, f"{path}: the modifier extension '{modifier.get('url')}' isn't supported, so the value set "
                        "can't be read.", {'url': modifier.get('url')}) for modifier in modifiers]


def concept_details(concept):
    """A listed code's designations and extensions as the value set lists them, or None"""
    return {key: concept[key] for key in CONCEPT_DETAILS if concept.get(key)} or None
