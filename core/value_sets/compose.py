"""
A ValueSet's compose as OCL reads it when the value set is written: what makes a compose invalid before anything is
turned into references (compose_errors), and what OCL keeps of each listed code beyond its code and display
(concept_details).
"""
from pydash import get

# what OCL keeps of a listed code (include.concept) besides its code and display (CollectionReference.concept_details)
CONCEPT_DETAILS = ('designation', 'extension')


def compose_errors(compose):
    """
    Why a compose can't be used as written, as messages that name where: an element that isn't the object or list
    FHIR makes it; a modifier extension, which changes what an element means and which OCL doesn't know (on the
    compose, an include or exclude, a listed code, its designations or a filter); a filter with no value; codes or
    filters with no code system (FHIR R4's vsd-2: what they select from is undefined); codes and filters together
    (vsd-3); no include (FHIR R4 makes compose.include 1..*); an inactive that isn't a boolean.
    """
    if not isinstance(compose, dict):
        return ['compose: it must be an object.']
    errors = modifier_errors('compose', compose) + own_errors(compose)
    for element in ('include', 'exclude'):
        items = compose.get(element) or []
        if not isinstance(items, list):
            errors.append(f'compose.{element}: it must be a list.')
            continue
        for index, item in enumerate(items):
            path = f'compose.{element}[{index}]'
            if not isinstance(item, dict):
                errors.append(f'{path}: it must be an object.')
                continue
            errors += modifier_errors(path, item)
            shape = shape_errors(path, item)
            if shape:
                errors += shape
                continue
            concepts, filters = item.get('concept') or [], item.get('filter') or []
            if (concepts or filters) and not item.get('system'):
                errors.append(f'{path}: codes and filters need the code system they come from (system).')
            if concepts and filters:  # FHIR R4's vsd-3
                errors.append(f'{path}: it lists codes or has filters, not both.')
            for position, concept in enumerate(concepts):
                errors += modifier_errors(f'{path}.concept[{position}]', concept)
                for which, designation in enumerate(concept.get('designation') or []):
                    errors += modifier_errors(f'{path}.concept[{position}].designation[{which}]', designation)
            for position, entry in enumerate(filters):
                errors += modifier_errors(f'{path}.filter[{position}]', entry)
                if get(entry, 'value') in (None, ''):
                    errors.append(
                        f"{path}.filter[{position}]: the filter on '{get(entry, 'property')}' "
                        f"({get(entry, 'op')}) has no value.")
    return errors


def own_errors(compose):
    """The compose's own: an inactive that isn't a boolean; no include (none, null or empty), or an include that names
    neither a code system nor a value set (FHIR R4's vsd-1), which would select nothing"""
    errors = []
    if 'inactive' in compose and not isinstance(compose['inactive'], bool):
        errors.append('compose.inactive: it must be a boolean.')
    includes = compose.get('include')
    if not includes:
        errors.append('compose.include: a compose includes at least one code system or value set.')
    for index, item in enumerate(includes if isinstance(includes, list) else []):
        if isinstance(item, dict) and not item.get('system') and not item.get('valueSet'):
            errors.append(f'compose.include[{index}]: it names a code system (system) or value sets (valueSet).')
    return errors


def shape_errors(path, item):
    """An include's or exclude's lists that aren't lists, or whose entries aren't what FHIR makes them"""
    errors = []
    for key, entries_are in (('concept', dict), ('filter', dict), ('valueSet', str)):
        if key not in item:
            continue
        entries = item[key]
        if not isinstance(entries, list) or not all(isinstance(entry, entries_are) for entry in entries):
            errors.append(f"{path}.{key}: it must be a list of {'objects' if entries_are is dict else 'strings'}.")
            continue
        if key == 'concept':
            for position, concept in enumerate(entries):
                if not isinstance(concept.get('code'), str) or not concept['code'].strip():
                    errors.append(f'{path}.concept[{position}]: a listed code needs its code.')
                designations = concept.get('designation') or []
                if not isinstance(designations, list) or not all(isinstance(entry, dict) for entry in designations):
                    errors.append(f'{path}.concept[{position}].designation: it must be a list of objects.')
    return errors


def modifier_errors(path, element):
    """An element's modifier extensions, each refused; a modifierExtension that isn't a list of objects, refused"""
    modifiers = element.get('modifierExtension') if isinstance(element, dict) else None
    if modifiers is None:
        return []
    if not isinstance(modifiers, list) or not all(isinstance(modifier, dict) for modifier in modifiers):
        return [f'{path}.modifierExtension: it must be a list of objects.']
    return [
        f"{path}: the modifier extension '{modifier.get('url')}' isn't supported, so the value set can't be read."
        for modifier in modifiers]


def concept_details(concept):
    """A listed code's designations and extensions as the value set lists them, or None"""
    return {key: concept[key] for key in CONCEPT_DETAILS if concept.get(key)} or None
