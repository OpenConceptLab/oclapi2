"""
Terminology resources for the engine's tests, written from the HL7 Terminology Ecosystem IG's test resources
(hl7.fhir.uv.tx-ecosystem, CC0), trimmed to what the tests read. Each crew adds the ones its tests need in a section
of its own. Functions return fresh copies, so a test can change one.
"""
import copy

CONCEPT_PROPERTIES = 'http://hl7.org/fhir/concept-properties'
TEST = 'http://hl7.org/fhir/test'
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'


def fresh(function):
    def copied(*args, **kwargs):
        return copy.deepcopy(function(*args, **kwargs))
    copied.__doc__ = function.__doc__
    return copied


# --- fhir-clean-core: code systems ---
@fresh
def simple():
    """simple/codesystem-simple.json: a hierarchy by nesting, a code property, status and notSelectable."""
    return {
        'resourceType': 'CodeSystem', 'language': 'en', 'id': 'simple', 'url': f'{TEST}/CodeSystem/simple',
        'version': '0.1.0', 'name': 'SimpleTestCodeSystem', 'title': 'Simple Test Code System', 'status': 'active',
        'experimental': False, 'caseSensitive': True, 'hierarchyMeaning': 'is-a', 'content': 'complete',
        'property': [
            {'code': 'dup', 'uri': f'{TEST}/CodeSystem/properties#dup', 'type': 'code'},
            {'code': 'prop', 'uri': f'{TEST}/CodeSystem/properties#prop', 'type': 'code'},
            {'code': 'status', 'uri': f'{CONCEPT_PROPERTIES}#status', 'type': 'code'},
            {'code': 'notSelectable', 'uri': f'{CONCEPT_PROPERTIES}#notSelectable', 'type': 'boolean'}],
        'concept': [
            {'code': 'code1', 'display': 'Display 1', 'definition': 'My first code',
             'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations', 'code': 'olde-english'},
                              'value': 'mine own first code'}],
             'property': [{'code': 'prop', 'valueCode': 'old'}]},
            {'code': 'code2', 'display': 'Display 2', 'definition': 'My second code',
             'designation': [{'language': 'de', 'value': 'Anzeige 2'}],
             'property': [{'code': 'prop', 'valueCode': 'new'}, {'code': 'notSelectable', 'valueBoolean': True},
                          {'code': 'status', 'valueCode': 'retired'}],
             'concept': [
                 {'code': 'code2a', 'display': 'Display 2a', 'definition': 'My 2a code',
                  'designation': [{'language': 'es', 'value': 'Mostrar 2a'}],
                  'property': [{'code': 'prop', 'valueCode': 'new'}],
                  'concept': [
                      {'code': 'code2aI', 'display': 'Display 2aI', 'property': [{'code': 'prop', 'valueCode': 'old'}]},
                      {'code': 'code2aII', 'display': 'Display 2aII',
                       'property': [{'code': 'prop', 'valueCode': 'new'}]}]},
                 {'code': 'code2b', 'display': 'Display 2b', 'property': [{'code': 'prop', 'valueCode': 'old'}]}]},
            {'code': 'code3', 'display': 'Display 3', 'definition': 'My third code',
             'property': [{'code': 'prop', 'valueCode': 'old'}, {'code': 'dup', 'valueCode': 'alpha'},
                          {'code': 'dup', 'valueCode': 'beta'}]}],
    }


@fresh
def not_selectable(variant='prop'):
    """notSelectable/codesystem-notSelectable-{prop,reprop,unprop,noprop}.json: codeU says nothing, codeS is
    selectable, codeNS isn't; the property declared with the standard uri, under another code, with another uri, or
    not at all."""
    declared = {
        'prop': [{'code': 'notSelectable', 'uri': f'{CONCEPT_PROPERTIES}#notSelectable', 'type': 'boolean'}],
        'reprop': [{'code': 'not-selectable', 'uri': f'{CONCEPT_PROPERTIES}#notSelectable', 'type': 'boolean'}],
        'unprop': [{'code': 'notSelectable', 'uri': f'{CONCEPT_PROPERTIES}#notSelectableX', 'type': 'boolean'}],
        'noprop': None,
    }[variant]
    code = 'not-selectable' if variant == 'reprop' else 'notSelectable'
    resource = {
        'resourceType': 'CodeSystem', 'url': f'{TEST}/CodeSystem/notSelectable-{variant}', 'version': '0.1.0',
        'status': 'active', 'content': 'complete', 'caseSensitive': True,
        'concept': [{'code': 'codeU', 'display': 'Code U'},
                    {'code': 'codeS', 'display': 'Code S', 'property': [{'code': code, 'valueBoolean': False}]},
                    {'code': 'codeNS', 'display': 'Code NS', 'property': [{'code': code, 'valueBoolean': True}]}]}
    if declared:
        resource['property'] = declared
    return resource


@fresh
def parents():
    """A hierarchy stated by a property meaning parent (tho's act-class: subsumedBy, concept-properties#parent), one
    concept with two parents."""
    def concept(code, *parent_codes):
        return {'code': code, 'display': f'Display {code}',
                'property': [{'code': 'subsumedBy', 'valueCode': parent} for parent in parent_codes]}
    return {
        'resourceType': 'CodeSystem', 'url': f'{TEST}/CodeSystem/parents', 'version': '1.0.0', 'status': 'active',
        'content': 'complete', 'caseSensitive': True, 'hierarchyMeaning': 'is-a',
        'property': [{'code': 'subsumedBy', 'uri': f'{CONCEPT_PROPERTIES}#parent', 'type': 'code'}],
        'concept': [concept('ROOT'), concept('A', 'ROOT'), concept('B', 'ROOT'), concept('AB', 'A', 'B'),
                    concept('AB1', 'AB'), concept('C')],
    }


@fresh
def case_insensitive():
    """case/codesystem-case-insensitive.json, trimmed."""
    return {'resourceType': 'CodeSystem', 'url': f'{TEST}/CodeSystem/case-insensitive', 'version': '0.1.0',
            'status': 'active', 'content': 'complete', 'caseSensitive': False,
            'concept': [{'code': 'code1', 'display': 'Display 1'}, {'code': 'code2', 'display': 'Display 2'}]}


@fresh
def statuses():
    """Concept status as the IG reads it: the status property (inactive, retired, deprecated), the inactive
    property, and the standards-status extension when no status property says."""
    return {
        'resourceType': 'CodeSystem', 'url': f'{TEST}/CodeSystem/statuses', 'version': '0.1.0', 'status': 'active',
        'content': 'complete', 'caseSensitive': True,
        'concept': [
            {'code': 'active', 'display': 'Active'},
            {'code': 'inactive', 'display': 'Inactive', 'property': [{'code': 'status', 'valueCode': 'inactive'}]},
            {'code': 'retired', 'display': 'Retired', 'property': [{'code': 'status', 'valueCode': 'retired'}]},
            {'code': 'deprecated', 'display': 'Deprecated',
             'property': [{'code': 'status', 'valueCode': 'deprecated'}]},
            {'code': 'flagged', 'display': 'Flagged', 'property': [{'code': 'inactive', 'valueBoolean': True}]},
            {'code': 'withdrawn', 'display': 'Withdrawn',
             'extension': [{'url': STANDARDS_STATUS, 'valueCode': 'withdrawn'}],
             'designation': [{'language': 'de', 'value': 'Alt', 'extension': [
                 {'url': STANDARDS_STATUS, 'valueCode': 'withdrawn'}]}]}],
    }


@fresh
def version_code_system(version='1.0.0'):
    """version/codesystem-version-{1,2}.json: two versions of one code system (semver)."""
    tag = version[:3]
    return {'resourceType': 'CodeSystem', 'language': 'en', 'url': f'{TEST}/CodeSystem/version', 'version': version,
            'versionAlgorithmCoding': {'system': 'http://hl7.org/fhir/version-algorithm', 'code': 'semver'},
            'status': 'active', 'content': 'complete', 'caseSensitive': True,
            'concept': [{'code': 'code1', 'display': f'Display 1 ({tag})'},
                        {'code': 'code2', 'display': f'Display 2 ({tag})'}]}


@fresh
def display_languages(variant='en'):
    """display/codesystem-{en,ende,ende-N,none}.json: English displays; German designations for both codes (ende),
    for code2 only (ende-N); or displays in no stated language (none)."""
    def concept(code, german=None):
        found = {'code': code, 'display': f'Code{code[-1]}'}
        if german:
            found['designation'] = [{'language': 'de', 'value': german}]
        return found
    resource = {'resourceType': 'CodeSystem', 'url': f'{TEST}/CodeSystem/lang-{variant}', 'version': '1.0.0',
                'status': 'active', 'content': 'complete', 'caseSensitive': True,
                'concept': [concept('code1', 'Anzeige1' if variant == 'ende' else None),
                            concept('code2', 'Anzeige21' if variant in ('ende', 'ende-N') else None)]}
    if variant != 'none':
        resource['language'] = 'en'
    return resource


# --- fhir-clean-validate: $validate-code ---
@fresh
def inactive():
    """inactive/codesystem-inactive.json: an active code, one the inactive property marks, one with status retired."""
    return {'resourceType': 'CodeSystem', 'language': 'en', 'url': f'{TEST}/CodeSystem/inactive', 'version': '0.1.0',
            'status': 'active', 'content': 'complete', 'caseSensitive': True,
            'concept': [{'code': 'codeActive', 'display': 'Display Active'},
                        {'code': 'codeInactive', 'display': 'Display inactive',
                         'property': [{'code': 'inactive', 'valueBoolean': True}]},
                        {'code': 'codeRetired', 'display': 'Display Retired',
                         'property': [{'code': 'status', 'valueCode': 'retired'}]}]}


@fresh
def en_multi():
    """language/codesystem-en-multi.json, trimmed: English displays, a German designation, a designation with no
    language."""
    return {'resourceType': 'CodeSystem', 'language': 'en', 'url': f'{TEST}/CodeSystem/en-multi', 'status': 'active',
            'content': 'complete', 'caseSensitive': True,
            'concept': [
                {'code': 'code1', 'display': 'Display 1', 'designation': [{'language': 'de', 'value': 'Anzeige 1'}]},
                {'code': 'code2', 'display': 'Display 2', 'designation': [{'value': 'Alternate Display 2'}]}]}


@fresh
def extensions():
    """extensions/codesystem-extensions.json, trimmed: a withdrawn German designation, a deprecated concept."""
    return {'resourceType': 'CodeSystem', 'language': 'en', 'url': f'{TEST}/CodeSystem/extensions', 'status': 'active',
            'content': 'complete', 'caseSensitive': True,
            'concept': [
                {'code': 'code2', 'display': 'Display 2', 'designation': [{
                    'language': 'de', 'value': '2nd Code',
                    'extension': [{'url': STANDARDS_STATUS, 'valueCode': 'withdrawn'}]}]},
                {'code': 'code5', 'display': 'Display 5',
                 'extension': [{'url': STANDARDS_STATUS, 'valueCode': 'deprecated'}]}]}


@fresh
def overload(version='1.0.0'):
    """overload/codesystem-overload-{1,2}.json: code1 in both versions, code2 with another display in each, code3 only
    in 1.0.0, code4 only in 2.0.0."""
    second = version == '2.0.0'
    return {'resourceType': 'CodeSystem', 'language': 'en', 'url': f'{TEST}/CodeSystem/overload', 'version': version,
            'status': 'active', 'content': 'complete', 'caseSensitive': True,
            'concept': [{'code': 'code1', 'display': 'Display 1'},
                        {'code': 'code2', 'display': 'Display #2' if second else 'Display 2'},
                        {'code': 'code4', 'display': 'Display 4'} if second else
                        {'code': 'code3', 'display': 'Display 3'}]}
