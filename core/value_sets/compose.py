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
    Why a compose can't be used as written, as messages that name where: a modifier extension, which changes what an
    element means and which OCL doesn't know (on the compose, an include or exclude, a listed code or a filter); a
    filter with no value; codes or filters with no code system (FHIR R4's vsd-2: what they select from is undefined).
    """
    if not isinstance(compose, dict):
        return ['compose: it must be an object.']
    errors = modifier_errors('compose', compose)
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
            concepts, filters = item.get('concept') or [], item.get('filter') or []
            if (concepts or filters) and not item.get('system'):
                errors.append(f'{path}: codes and filters need the code system they come from (system).')
            for position, concept in enumerate(concepts):
                errors += modifier_errors(f'{path}.concept[{position}]', concept)
            for position, entry in enumerate(filters):
                errors += modifier_errors(f'{path}.filter[{position}]', entry)
                if get(entry, 'value') in (None, ''):
                    errors.append(
                        f"{path}.filter[{position}]: the filter on '{get(entry, 'property')}' "
                        f"({get(entry, 'op')}) has no value.")
    return errors


def modifier_errors(path, element):
    if not isinstance(element, dict):
        return []
    return [
        f"{path}: the modifier extension '{get(extension, 'url')}' isn't supported, so the value set can't be read."
        for extension in element.get('modifierExtension') or []]


def concept_details(concept):
    """A listed code's designations and extensions as the value set lists them, or None"""
    if not isinstance(concept, dict):
        return None
    return {key: concept[key] for key in CONCEPT_DETAILS if concept.get(key)} or None
