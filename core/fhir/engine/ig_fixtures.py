"""
Terminology resources for the engine's tests, written from the HL7 Terminology Ecosystem IG's test resources
(hl7.fhir.uv.tx-ecosystem, CC0), trimmed to what the tests read. Each crew adds the ones its tests need in a section
of its own. Functions return fresh copies, so a test can change one.
"""
import copy

from django.db.models import Q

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


# --- fhir-clean-ops: $expand, $lookup, $subsumes and $translate ---
SD = 'http://hl7.org/fhir/StructureDefinition'
ELEMENT_COMMENT = 'http://hl7.org/fhir/6.0/StructureDefinition/extension-ConceptMap.group.element.comment'


@fresh
def simple_full():
    """simple/codesystem-simple.json: the simple code system as the IG has it, designations and definitions
    included."""
    return {'resourceType': 'CodeSystem',
            'language': 'en',
            'id': 'simple',
            'url': f'{TEST}/CodeSystem/simple',
            'version': '0.1.0',
            'name': 'SimpleTestCodeSystem',
            'title': 'Simple Test Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'hierarchyMeaning': 'is-a',
            'content': 'complete',
            'property': [{'code': 'dup',
                          'uri': f'{TEST}/CodeSystem/properties#dup',
                          'description': 'A property a concept may carry more than one value for',
                          'type': 'code'},
                         {'code': 'prop',
                          'uri': f'{TEST}/CodeSystem/properties#prop',
                          'type': 'code'},
                         {'code': 'status', 'uri': f'{CONCEPT_PROPERTIES}#status', 'type': 'code'},
                         {'code': 'notSelectable',
                          'uri': f'{CONCEPT_PROPERTIES}#notSelectable',
                          'type': 'boolean'}],
            'concept': [{'code': 'code1',
                         'display': 'Display 1',
                         'definition': 'My first code',
                         'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                  'code': 'olde-english'},
                                          'value': 'mine own first code'}],
                         'property': [{'code': 'prop', 'valueCode': 'old'}]},
                        {'code': 'code2',
                         'display': 'Display 2',
                         'definition': 'My second code, with children',
                         'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                  'code': 'olde-english'},
                                          'value': 'mine own second code'}],
                         'property': [{'code': 'prop', 'valueCode': 'new'},
                                      {'code': 'notSelectable', 'valueBoolean': True},
                                      {'code': 'status', 'valueCode': 'retired'}],
                         'concept': [{'code': 'code2a',
                                      'display': 'Display 2a',
                                      'definition': 'My first second level code',
                                      'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                               'code': 'olde-english'},
                                                       'value': "mine own first code yond's issue of the second "
                                                                'code'}],
                                      'property': [{'code': 'prop', 'valueCode': 'new'}],
                                      'concept': [{'code': 'code2aI',
                                                   'display': 'Display 2aI',
                                                   'definition': 'My first third level code',
                                                   'property': [{'code': 'prop', 'valueCode': 'old'}]},
                                                  {'code': 'code2aII',
                                                   'display': 'Display 2aII',
                                                   'definition': 'My second third level code',
                                                   'property': [{'code': 'prop', 'valueCode': 'new'}]}]},
                                     {'code': 'code2b',
                                      'display': 'Display 2b',
                                      'definition': 'My second second level code',
                                      'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                               'code': 'olde-english'},
                                                       'value': 'Mine own second second leveleth code'}],
                                      'property': [{'code': 'prop', 'valueCode': 'old'}]}]},
                        {'code': 'code3',
                         'display': 'Display 3',
                         'definition': 'Serum Cholesterol',
                         'property': [{'code': 'prop', 'valueCode': 'old'},
                                      {'code': 'dup', 'valueCode': 'alpha'},
                                      {'code': 'dup', 'valueCode': 'beta'}]}]}

@fresh
def simple_all():
    """simple/valueset-all.json: all of the simple code system."""
    return {'resourceType': 'ValueSet',
            'id': 'simple-all',
            'url': f'{TEST}/ValueSet/simple-all',
            'version': '5.0.0',
            'name': 'SimpleValueSetAll',
            'title': 'Simple ValueSet All',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/simple'}]}}

@fresh
def simple_active():
    """simple/valueset-active.json: the simple code system's active codes (compose.inactive false)."""
    return {'resourceType': 'ValueSet',
            'id': 'simple-active',
            'url': f'{TEST}/ValueSet/simple-active',
            'version': '5.0.0',
            'name': 'SimpleValueSetActive',
            'title': 'Simple ValueSet Active',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'inactive': False, 'include': [{'system': f'{TEST}/CodeSystem/simple'}]}}

@fresh
def simple_enumerated():
    """simple/valueset-enumerated.json: five codes of the simple code system, listed."""
    return {'resourceType': 'ValueSet',
            'id': 'simple-enumerated',
            'url': f'{TEST}/ValueSet/simple-enumerated',
            'version': '5.0.0',
            'name': 'SimpleValueSetEnumerated',
            'title': 'Simple ValueSet Enumerated',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/simple',
                                     'concept': [{'code': 'code1'},
                                                 {'code': 'code2'},
                                                 {'code': 'code3'},
                                                 {'code': 'code2a'},
                                                 {'code': 'code2b'}]}]}}

@fresh
def simple_isa():
    """simple/valueset-filter-isa.json: is-a code2 in the simple code system."""
    return {'resourceType': 'ValueSet',
            'id': 'simple-filter-isa',
            'url': f'{TEST}/ValueSet/simple-filter-isa',
            'version': '5.0.0',
            'name': 'SimpleValueSetFilterIsA',
            'title': 'Simple ValueSet Filter by Is-A',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/simple',
                                     'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'code2'}]}]}}

@fresh
def extensions_cs():
    """extensions/codesystem-extensions.json: a code system without a version, with designations in German."""
    return {'resourceType': 'CodeSystem',
            'language': 'en',
            'id': 'extensions',
            'url': f'{TEST}/CodeSystem/extensions',
            'name': 'ExtensionsTestCodeSystem',
            'title': 'Extensions Test Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'content': 'complete',
            'property': [{'code': 'prop',
                          'uri': f'{TEST}/CodeSystem/properties#prop',
                          'type': 'code'},
                         {'code': 'alternateCode',
                          'uri': f'{CONCEPT_PROPERTIES}#alternateCode',
                          'description': 'This property contains an alternative code that may be used to identify '
                                         'this concept instead of the primary code',
                          'type': 'code'}],
            'concept': [{'code': 'code1',
                         'display': 'Display 1',
                         'definition': 'My first code',
                         'extension': [{'url': f'{SD}/codesystem-conceptOrder',
                                        'valueInteger': 6}],
                         'designation': [{'language': 'de',
                                          'value': 'Mein erster Code',
                                          'extension': [{'url': f'{SD}/coding-sctdescid',
                                                         'valueId': '234234'}]}]},
                        {'code': 'code2',
                         'display': 'Display 2',
                         'definition': 'My second code',
                         'extension': [{'url': f'{SD}/codesystem-conceptOrder',
                                        'valueInteger': 5}],
                         'designation': [{'language': 'de',
                                          'value': '2nd Code',
                                          'extension': [{'url': STANDARDS_STATUS,
                                                         'valueCode': 'withdrawn'}]}]},
                        {'code': 'code3',
                         'display': 'Display 3',
                         'definition': 'My third code',
                         'extension': [{'url': f'{SD}/rendering-style',
                                        'valueString': 'font-weight: bold; font-decoration: strikethrough'},
                                       {'url': f'{SD}/rendering-xhtml',
                                        'valueString': '<span style="color: maroon">This is a dumb way to do '
                                                       'things</span>'},
                                       {'url': f'{SD}/codesystem-conceptOrder',
                                        'valueInteger': 4}]},
                        {'code': 'code4',
                         'display': 'Display 4',
                         'definition': 'My fourth code',
                         'extension': [{'url': f'{SD}/codesystem-conceptOrder',
                                        'valueInteger': 3}]},
                        {'code': 'code5',
                         'display': 'Display 5',
                         'definition': 'My fifth code',
                         'extension': [{'url': f'{SD}/codesystem-conceptOrder',
                                        'valueInteger': 2},
                                       {'url': STANDARDS_STATUS,
                                        'valueCode': 'deprecated'}]},
                        {'code': 'code6',
                         'display': 'Display 6',
                         'definition': 'My sixth code',
                         'extension': [{'url': f'{SD}/codesystem-conceptOrder',
                                        'valueInteger': 1}]}]}

@fresh
def search_cs():
    """search/codesystem-search.json: a code system with a hierarchy and German designations."""
    return {'resourceType': 'CodeSystem',
            'url': f'{TEST}/CodeSystem/search',
            'name': 'ExcludeTestSystem',
            'status': 'active',
            'experimental': False,
            'caseSensitive': True,
            'content': 'complete',
            'concept': [{'code': 'individual',
                         'display': 'Individual',
                         'definition': 'An individual report that provides information on the performance for a '
                                       'given measure with respect to a single subject.'},
                        {'code': 'subject-list',
                         'display': 'Subject List',
                         'definition': 'A subject list report that includes a listing of subjects that satisfied '
                                       'each population criteria in the measure.'},
                        {'code': 'summary',
                         'display': 'Summary',
                         'definition': 'A summary report that returns the number of members in each population '
                                       'criteria for the measure.',
                         'designation': [{'language': 'de', 'value': 'Zusammenfassung'}]},
                        {'code': 'data-exchange',
                         'display': 'Data Exchange',
                         'designation': [{'language': 'de', 'value': 'Datenaustausch'}],
                         'concept': [{'code': 'data-exchange1', 'display': 'Data Exchange1'},
                                     {'code': 'data-exchange2', 'display': 'Data Exchange2'},
                                     {'code': 'data-exchange3', 'display': 'Data Exchange3'}]}]}

@fresh
def search_all():
    """search/valueset-search-all.json: all of the search code system."""
    return {'resourceType': 'ValueSet',
            'url': f'{TEST}/ValueSet/search-all',
            'version': '6.0.0',
            'name': 'SearchAllTest',
            'status': 'draft',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/search'}]}}

@fresh
def search_filter():
    """search/valueset-search-filter.json: is-a data-exchange in the search code system."""
    return {'resourceType': 'ValueSet',
            'url': f'{TEST}/ValueSet/search-filter',
            'version': '6.0.0',
            'name': 'SearchFilterTest',
            'status': 'draft',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/search',
                                     'filter': [{'property': 'code', 'op': 'is-a', 'value': 'data-exchange'}]}]}}

@fresh
def overload_1():
    """overload/codesystem-overload-1.json: version 1.0.0 of the overload code system."""
    return {'resourceType': 'CodeSystem',
            'language': 'en',
            'id': 'simple',
            'url': f'{TEST}/CodeSystem/overload',
            'version': '1.0.0',
            'name': 'SimpleTestCodeSystem',
            'title': 'Simple Test Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'hierarchyMeaning': 'is-a',
            'content': 'complete',
            'concept': [{'code': 'code1', 'display': 'Display 1', 'definition': 'My first code'},
                        {'code': 'code2', 'display': 'Display 2', 'definition': 'My second code'},
                        {'code': 'code3', 'display': 'Display 3', 'definition': 'My Third Code'}]}

@fresh
def overload_2():
    """overload/codesystem-overload-2.json: version 2.0.0 of the overload code system."""
    return {'resourceType': 'CodeSystem',
            'language': 'en',
            'id': 'simple',
            'url': f'{TEST}/CodeSystem/overload',
            'version': '2.0.0',
            'name': 'SimpleTestCodeSystem',
            'title': 'Simple Test Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'hierarchyMeaning': 'is-a',
            'content': 'complete',
            'concept': [{'code': 'code1', 'display': 'Display 1', 'definition': 'My first code'},
                        {'code': 'code2', 'display': 'Display #2', 'definition': 'Code Number 2'},
                        {'code': 'code4', 'display': 'Display 4', 'definition': 'My Fourth Code'}]}

@fresh
def overload_all():
    """overload/valueset-overload-all.json: all of both versions of the overload code system."""
    return {'resourceType': 'ValueSet',
            'id': 'overload-all',
            'url': f'{TEST}/ValueSet/overload-all',
            'version': '5.0.0',
            'name': 'OverloadValueSetAll',
            'title': 'Overload ValueSet All',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/overload', 'version': '1.0.0'},
                                    {'system': f'{TEST}/CodeSystem/overload', 'version': '2.0.0'}]}}

@fresh
def overload_all_merged():
    """overload/valueset-overload-all-merged.json: the same, with versionsMatch."""
    return {'resourceType': 'ValueSet',
            'id': 'overload-all-merged',
            'url': f'{TEST}/ValueSet/overload-all-merged',
            'version': '5.0.0',
            'name': 'OverloadValueSetAll',
            'title': 'Overload ValueSet All',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'extension': [{'url': f'{SD}/valueset-expansion-parameter',
                                       'extension': [{'url': 'name', 'valueCode': 'versionsMatch'},
                                                     {'url': 'value', 'valueString': 'true'}]}],
                        'include': [{'system': f'{TEST}/CodeSystem/overload', 'version': '1.0.0'},
                                    {'system': f'{TEST}/CodeSystem/overload', 'version': '2.0.0'}]}}

@fresh
def deprecated_cs():
    """deprecated/codesystem-deprecated.json: a code system whose standards-status is deprecated."""
    return {'resourceType': 'CodeSystem',
            'id': 'deprecated',
            'extension': [{'url': STANDARDS_STATUS,
                           'valueCode': 'deprecated'}],
            'url': f'{TEST}/CodeSystem/deprecated',
            'version': '0.1.0',
            'name': 'DeprecatedTestCodeSystem',
            'title': 'Deprecated Test Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'content': 'complete',
            'concept': [{'code': 'code1', 'display': 'Display 1', 'definition': 'My first code'},
                        {'code': 'code2',
                         'display': 'Display 2',
                         'definition': 'My second code, with children',
                         'concept': [{'code': 'code2a',
                                      'display': 'Display 2a',
                                      'definition': 'My first second level code',
                                      'concept': [{'code': 'code2aI',
                                                   'display': 'Display 2aI',
                                                   'definition': 'My first third level code'},
                                                  {'code': 'code2aII',
                                                   'display': 'Display 2aII',
                                                   'definition': 'My second third level code'}]},
                                     {'code': 'code2b',
                                      'display': 'Display 2b',
                                      'definition': 'My second second level code'}]},
                        {'code': 'code3', 'display': 'Display 3', 'definition': 'Serum Cholesterol'}]}

@fresh
def draft_cs():
    """deprecated/codesystem-draft.json: a draft code system."""
    return {'resourceType': 'CodeSystem',
            'id': 'draft',
            'url': f'{TEST}/CodeSystem/draft',
            'version': '0.1.0',
            'name': 'DraftTestCodeSystem',
            'title': 'Draft Test Code System',
            'status': 'draft',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'content': 'complete',
            'concept': [{'code': 'code1', 'display': 'Display 1', 'definition': 'My first code'},
                        {'code': 'code2', 'display': 'Display 2', 'definition': 'My second code, with children'},
                        {'code': 'code3', 'display': 'Display 3', 'definition': 'Serum Cholesterol'}]}

@fresh
def withdrawn_vs():
    """deprecated/valueset-withdrawn.json: a withdrawn value set of the deprecated code system."""
    return {'resourceType': 'ValueSet',
            'id': 'withdrawn',
            'extension': [{'url': STANDARDS_STATUS,
                           'valueCode': 'withdrawn'}],
            'url': f'{TEST}/ValueSet/withdrawn',
            'version': '5.0.0',
            'name': 'WithdrawnValueSetAll',
            'title': 'Withdrawn ValueSet All',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/deprecated'}]}}

@fresh
def deprecating_vs():
    """deprecated/valueset-deprecating.json: a value set that deprecates two of the codes it lists."""
    return {'resourceType': 'ValueSet',
            'id': 'withdrawn',
            'url': f'{TEST}/ValueSet/deprecating',
            'version': '5.0.0',
            'name': 'DeprecatingValueSetAll',
            'title': 'Deprecating ValueSet All',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/draft',
                                     'concept': [{'code': 'code1'},
                                                 {'code': 'code2',
                                                  'extension': [{'url': f'{SD}/valueset-deprecated',
                                                                 'valueCode': 'true'}]},
                                                 {'code': 'code3',
                                                  'extension': [{'url': STANDARDS_STATUS,
                                                                 'valueCode': 'deprecated'}]}]}]}}

@fresh
def fragment_cs():
    """fragment/codesystem-fragment.json: a code system whose content is a fragment."""
    return {'resourceType': 'CodeSystem',
            'language': 'en',
            'id': 'fragment',
            'url': f'{TEST}/CodeSystem/fragment',
            'version': '0.1.0',
            'name': 'FragmentTestCodeSystem',
            'title': 'Fragment Test Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'hierarchyMeaning': 'is-a',
            'content': 'fragment',
            'property': [{'code': 'prop',
                          'uri': f'{TEST}/CodeSystem/properties#prop',
                          'type': 'code'},
                         {'code': 'status', 'uri': f'{CONCEPT_PROPERTIES}#status', 'type': 'code'},
                         {'code': 'notSelectable',
                          'uri': f'{CONCEPT_PROPERTIES}#notSelectable',
                          'type': 'boolean'}],
            'concept': [{'code': 'code1',
                         'display': 'Display 1',
                         'definition': 'My first code',
                         'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                  'code': 'olde-english'},
                                          'value': 'mine own first code'}],
                         'property': [{'code': 'prop', 'valueCode': 'old'}]},
                        {'code': 'code2',
                         'display': 'Display 2',
                         'definition': 'My second code, with children',
                         'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                  'code': 'olde-english'},
                                          'value': 'mine own second code'}],
                         'property': [{'code': 'prop', 'valueCode': 'new'},
                                      {'code': 'notSelectable', 'valueBoolean': True},
                                      {'code': 'status', 'valueCode': 'retired'}],
                         'concept': [{'code': 'code2a',
                                      'display': 'Display 2a',
                                      'definition': 'My first second level code',
                                      'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                               'code': 'olde-english'},
                                                       'value': "mine own first code yond's issue of the second "
                                                                'code'}],
                                      'property': [{'code': 'prop', 'valueCode': 'new'}],
                                      'concept': [{'code': 'code2aI',
                                                   'display': 'Display 2aI',
                                                   'definition': 'My first third level code',
                                                   'property': [{'code': 'prop', 'valueCode': 'old'}]},
                                                  {'code': 'code2aII',
                                                   'display': 'Display 2aII',
                                                   'definition': 'My second third level code',
                                                   'property': [{'code': 'prop', 'valueCode': 'new'}]}]},
                                     {'code': 'code2b',
                                      'display': 'Display 2b',
                                      'definition': 'My second second level code',
                                      'designation': [{'use': {'system': f'{TEST}/CodeSystem/designations',
                                                               'code': 'olde-english'},
                                                       'value': 'Mine own second second leveleth code'}],
                                      'property': [{'code': 'prop', 'valueCode': 'old'}]}]},
                        {'code': 'code3',
                         'display': 'Display 3',
                         'definition': 'Serum Cholesterol',
                         'property': [{'code': 'prop', 'valueCode': 'old'}]}]}

@fresh
def fragment_vs():
    """fragment/valueset-fragment.json: all of the fragment code system."""
    return {'resourceType': 'ValueSet',
            'id': 'fragment',
            'url': f'{TEST}/ValueSet/fragment',
            'version': '5.0.0',
            'name': 'FragmentValueSetAll',
            'title': 'Fragment ValueSet All',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/fragment'}]}}

@fresh
def translate_source():
    """translate/codesystem-source.json: the source code system of the translate suites."""
    return {'resourceType': 'CodeSystem',
            'language': 'en',
            'id': 'source',
            'url': f'{TEST}/CodeSystem/source',
            'version': '0.1.0',
            'name': 'SourceCodeSystem',
            'title': 'Source Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'content': 'complete',
            'concept': [{'code': 'code-1', 'display': 'Display 1', 'definition': 'My first code'},
                        {'code': 'code-2',
                         'display': 'Display 2',
                         'definition': 'My second code',
                         'concept': [{'code': 'code-2b', 'display': 'Display 2b', 'definition': 'My first code'}]},
                        {'code': 'code-3', 'display': 'Display 3', 'definition': 'My third code'},
                        {'code': 'code-4', 'display': 'Display 4', 'definition': 'My fourth code'},
                        {'code': 'code-5', 'display': 'Display 5', 'definition': 'My fifth code'},
                        {'code': 'code-6', 'display': 'Display 6', 'definition': 'My sixth code'}]}

@fresh
def translate_target():
    """translate/codesystem-target.json: the target code system of the translate suites."""
    return {'resourceType': 'CodeSystem',
            'language': 'en',
            'id': 'target',
            'url': f'{TEST}/CodeSystem/target',
            'version': '0.1.0',
            'name': 'TargetCodeSystem',
            'title': 'Target Code System',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'caseSensitive': True,
            'content': 'complete',
            'concept': [{'code': 'code1', 'display': 'Display 1', 'definition': 'My first code'},
                        {'code': 'code2', 'display': 'Display 2', 'definition': 'My second code'},
                        {'code': 'code3', 'display': 'Display 3', 'definition': 'My third code'},
                        {'code': 'code4', 'display': 'Display 4', 'definition': 'My fourth code'},
                        {'code': 'code5', 'display': 'Display 5', 'definition': 'My fifth code'},
                        {'code': 'code6', 'display': 'Display 6', 'definition': 'My sixth code'}]}

@fresh
def translate_source_vs():
    """translate/valueset-source.json: the source scope: some of the source codes."""
    return {'resourceType': 'ValueSet',
            'id': 'source',
            'url': f'{TEST}/ValueSet/source',
            'version': '5.0.0',
            'name': 'SourceValueSet',
            'title': 'Source ValueSet',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/source',
                                     'concept': [{'code': 'code-1'},
                                                 {'code': 'code-2'},
                                                 {'code': 'code-2b'},
                                                 {'code': 'code-3'},
                                                 {'code': 'code-4'},
                                                 {'code': 'code-5'}]}]}}

@fresh
def translate_target_vs():
    """translate/valueset-target.json: the target scope: all of the target code system."""
    return {'resourceType': 'ValueSet',
            'id': 'target',
            'url': f'{TEST}/ValueSet/target',
            'version': '5.0.0',
            'name': 'TargetValueSet',
            'title': 'Target ValueSet',
            'status': 'active',
            'experimental': False,
            'date': '2023-04-01',
            'publisher': 'FHIR Project',
            'compose': {'include': [{'system': f'{TEST}/CodeSystem/target'}]}}

@fresh
def concept_map_full():
    """translate/ConceptMap-full.json: every relationship, a comment, noMap, and unmapped fixed."""
    return {'resourceType': 'ConceptMap',
            'id': 'full',
            'url': f'{TEST}/ConceptMap/full',
            'version': '0.1.0',
            'name': 'FullConceptMapExample',
            'title': 'Full Concept Map Example',
            'status': 'draft',
            'date': '2024-04-11',
            'publisher': 'HL7, Inc',
            'sourceScopeUri': f'{TEST}/ValueSet/source',
            'targetScopeUri': f'{TEST}/ValueSet/target',
            'group': [{'source': f'{TEST}/CodeSystem/source',
                       'target': f'{TEST}/CodeSystem/target',
                       'element': [{'code': 'code-1', 'target': [{'code': 'code1', 'relationship': 'equivalent'}]},
                                   {'extension': [{'url': ELEMENT_COMMENT,
                                                   'valueString': 'source comments'}],
                                    'code': 'code-2',
                                    'target': [{'code': 'code2', 'relationship': 'source-is-broader-than-target'}]},
                                   {'code': 'code-3',
                                    'target': [{'code': 'code3',
                                                'relationship': 'source-is-narrower-than-target',
                                                'comment': 'target comments'}]},
                                   {'code': 'code-2b',
                                    'target': [{'code': 'code2b', 'relationship': 'not-related-to'}]},
                                   {'extension': [{'url': ELEMENT_COMMENT,
                                                   'valueString': 'This is not mapped'}],
                                    'code': 'code-4',
                                    'noMap': True}],
                       'unmapped': {'mode': 'fixed',
                                    'code': 'code4',
                                    'display': 'code Number 4',
                                    'relationship': 'related-to'}}]}

@fresh
def concept_map_othermap():
    """translate/ConceptMap-othermap.json: unmapped other-map (to othermap2)."""
    return {'resourceType': 'ConceptMap',
            'id': 'othermap',
            'url': f'{TEST}/ConceptMap/othermap',
            'version': '0.1.0',
            'name': 'OtherMapConceptMapExample',
            'title': 'Other Map Concept Map Example',
            'status': 'draft',
            'date': '2024-04-11',
            'publisher': 'HL7, Inc',
            'sourceScopeUri': f'{TEST}/ValueSet/source',
            'targetScopeUri': f'{TEST}/ValueSet/target',
            'group': [{'source': f'{TEST}/CodeSystem/source',
                       'target': f'{TEST}/CodeSystem/target',
                       'element': [{'code': 'code-7', 'target': [{'code': 'code7', 'relationship': 'equivalent'}]}],
                       'unmapped': {'mode': 'other-map',
                                    'otherMap': f'{TEST}/ConceptMap/othermap2'}}]}

@fresh
def concept_map_othermap2():
    """translate/ConceptMap-othermap2.json: unmapped fixed."""
    return {'resourceType': 'ConceptMap',
            'id': 'othermap2',
            'url': f'{TEST}/ConceptMap/othermap2',
            'version': '0.1.0',
            'name': 'OtherMap2ConceptMapExample',
            'title': 'Other Map 2 Concept Map Example',
            'status': 'draft',
            'date': '2024-04-11',
            'publisher': 'HL7, Inc',
            'sourceScopeUri': f'{TEST}/ValueSet/source',
            'targetScopeUri': f'{TEST}/ValueSet/target',
            'group': [{'source': f'{TEST}/CodeSystem/source',
                       'target': f'{TEST}/CodeSystem/target',
                       'element': [{'code': 'code-8', 'target': [{'code': 'code8', 'relationship': 'equivalent'}]}],
                       'unmapped': {'mode': 'fixed',
                                    'code': 'code7',
                                    'display': 'code Number 7',
                                    'relationship': 'related-to'}}]}

@fresh
def concept_map_novs():
    """translate/ConceptMap-novs.json: a map that declares no scope."""
    return {'resourceType': 'ConceptMap',
            'id': 'novs',
            'url': f'{TEST}/ConceptMap/novs',
            'version': '0.1.0',
            'name': 'FullConceptMapExampleNoVS',
            'title': 'Full Concept Map Example (No ValuesSet)',
            'status': 'draft',
            'date': '2024-04-11',
            'publisher': 'HL7, Inc',
            'group': [{'source': f'{TEST}/CodeSystem/simple-mod',
                       'target': f'{TEST}/CodeSystem/simple',
                       'element': [{'code': 'code-1', 'target': [{'code': 'code1', 'relationship': 'equivalent'}]}],
                       'unmapped': {'mode': 'fixed', 'code': 'temp', 'relationship': 'related-to'}}]}

@fresh
def act_class_part():
    """tho/cs-act-class.json, the concepts its $subsumes cases use: a flat list whose hierarchy is its subsumedBy
    properties (concept-properties#parent), ENTRY with two parents."""
    return {'resourceType': 'CodeSystem',
            'id': 'act-class',
            'url': f'{TEST}s/CodeSystem/act-class',
            'status': 'active',
            'caseSensitive': True,
            'hierarchyMeaning': 'is-a',
            'content': 'complete',
            'property': [{'code': 'status', 'uri': f'{CONCEPT_PROPERTIES}#status', 'type': 'code'},
                         {'code': 'notSelectable',
                          'uri': f'{CONCEPT_PROPERTIES}#notSelectable',
                          'type': 'boolean'},
                         {'code': 'subsumedBy',
                          'uri': f'{CONCEPT_PROPERTIES}#parent',
                          'type': 'code'}],
            'concept': [{'code': 'ACT', 'display': 'act', 'property': [{'code': 'status', 'valueCode': 'active'}]},
                        {'code': 'ENTRY',
                         'display': 'entry',
                         'property': [{'code': 'status', 'valueCode': 'retired'},
                                      {'code': 'subsumedBy', 'valueCode': '_ActClassContainer'},
                                      {'code': 'subsumedBy', 'valueCode': '_ActContainer'}]},
                        {'code': 'COMPOSITION',
                         'display': 'composition',
                         'property': [{'code': 'status', 'valueCode': 'active'},
                                      {'code': 'subsumedBy', 'valueCode': '_ActClassRecordOrganizer'}]},
                        {'code': 'FOLDER',
                         'display': 'folder',
                         'property': [{'code': 'status', 'valueCode': 'active'},
                                      {'code': 'subsumedBy', 'valueCode': '_ActClassRecordOrganizer'}]},
                        {'code': '_ActClassRecordOrganizer',
                         'display': 'record organizer',
                         'property': [{'code': 'notSelectable', 'valueBoolean': True},
                                      {'code': 'status', 'valueCode': 'active'},
                                      {'code': 'subsumedBy', 'valueCode': 'ACT'}]},
                        {'code': '_ActClassContainer',
                         'display': 'ActClassContainer',
                         'property': [{'code': 'notSelectable', 'valueBoolean': True},
                                      {'code': 'status', 'valueCode': 'retired'},
                                      {'code': 'subsumedBy', 'valueCode': 'ACT'}]},
                        {'code': '_ActContainer',
                         'display': 'ActClassContainer',
                         'property': [{'code': 'notSelectable', 'valueBoolean': True},
                                      {'code': 'status', 'valueCode': 'retired'},
                                      {'code': 'subsumedBy', 'valueCode': 'ACT'}]},
                        {'code': 'DOC',
                         'display': 'document',
                         'property': [{'code': 'status', 'valueCode': 'active'},
                                      {'code': 'subsumedBy', 'valueCode': 'COMPOSITION'}]},
                        {'code': 'DOCCLIN',
                         'display': 'clinical document',
                         'property': [{'code': 'status', 'valueCode': 'active'},
                                      {'code': 'subsumedBy', 'valueCode': 'DOC'}]},
                        {'code': 'CDALVLONE',
                         'display': 'CDA Level One clinical document',
                         'property': [{'code': 'status', 'valueCode': 'active'},
                                      {'code': 'subsumedBy', 'valueCode': 'DOCCLIN'}]}]}


# --- fhir-c-codes: reserved code spaces and extension-codes supplements (extension-codes/) ---
EC_BASE = f'{TEST}/CodeSystem/ec-base'
RESERVED_CODE_SPACE = 'http://hl7.org/fhir/StructureDefinition/codesystem-reservedCodeSpace'
SUPPLEMENT_TYPE = 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-type'
SUPPLEMENT_GLOBAL = 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global'


@fresh
def ec_base():
    """codesystem-ec-base.json: A1 and A2, and two reserved code spaces: X.+ (no default display) and Z.+ (Local
    Code)."""
    return {
        'resourceType': 'CodeSystem', 'id': 'ec-base', 'url': EC_BASE, 'version': '1.0.0', 'name': 'ExtensionCodesBase',
        'title': 'Extension Codes Base', 'status': 'active', 'language': 'en', 'caseSensitive': True,
        'content': 'complete',
        'extension': [
            {'url': RESERVED_CODE_SPACE, 'extension': [
                {'url': 'reservedCodeSpace', 'valueString': 'X.+'},
                {'url': 'description', 'valueMarkdown': 'Codes that start with X are reserved for users to define'}]},
            {'url': RESERVED_CODE_SPACE, 'extension': [
                {'url': 'reservedCodeSpace', 'valueString': 'Z.+'},
                {'url': 'description', 'valueMarkdown': 'Codes that start with Z are reserved for local use'},
                {'url': 'default-display', 'valueString': 'Local Code'}]}],
        'concept': [{'code': 'A1', 'display': 'Code A1'}, {'code': 'A2', 'display': 'Code A2'}]}


def ec_supplement(variant='global'):
    """codesystem-ec-global.json (global: XG1, XG2 and a display for A2) or codesystem-ec-local.json (XL1, XL2)."""
    flags = [{'url': SUPPLEMENT_TYPE, 'valueCode': 'extension-codes'}]
    if variant == 'global':
        flags.append({'url': SUPPLEMENT_GLOBAL, 'valueBoolean': True})
        concepts = [{'code': 'XG1', 'display': 'Global Code One'}, {'code': 'XG2', 'display': 'Global Code Two'},
                    {'code': 'A2', 'display': 'Code A2 (from the supplement)'}]
    else:
        concepts = [{'code': 'XL1', 'display': 'Local Code One'}, {'code': 'XL2', 'display': 'Local Code Two'}]
    return {
        'resourceType': 'CodeSystem', 'id': f'ec-{variant}', 'url': f'{TEST}/CodeSystem/ec-{variant}',
        'version': '1.0.0', 'status': 'active', 'language': 'en', 'content': 'supplement',
        'supplements': f'{EC_BASE}|1.0.0', 'extension': flags, 'concept': concepts}


def ec_value_set(name, include):
    """valueset-ec-<name>.json: one include of ec-base (`include`, its concept or filter)."""
    return {'resourceType': 'ValueSet', 'id': f'ec-{name}', 'url': f'{TEST}/ValueSet/ec-{name}', 'version': '1.0.0',
            'status': 'active', 'compose': {'include': [{'system': EC_BASE, **copy.deepcopy(include)}]}}


EC_VALUE_SETS = {
    'all': {},
    'listed': {'concept': [{'code': 'A1'}, {'code': 'X99'}]},
    'concept-in': {'filter': [{'property': 'concept', 'op': 'in', 'value': 'A1,X99'}]},
    'concept-not-in': {'filter': [{'property': 'concept', 'op': 'not-in', 'value': 'A1'}]},
    'code-not-in': {'filter': [{'property': 'code', 'op': 'not-in', 'value': 'A1'}]},
    'is-not-a': {'filter': [{'property': 'concept', 'op': 'is-not-a', 'value': 'A1'}]},
    'regex': {'filter': [{'property': 'code', 'op': 'regex', 'value': 'X.*'}]},
}


# --- fhir-c-codes: supplement properties in filters (extensions/) ---
EXTENSIONS_SUPPLEMENT = f'{TEST}/CodeSystem/supplement'


@fresh
def extensions_supplement():
    """extensions/codesystem-supplement.json, trimmed to its properties: prop1, which code5 has as value1."""
    return {
        'resourceType': 'CodeSystem', 'language': 'en', 'id': 'supplement', 'url': EXTENSIONS_SUPPLEMENT,
        'version': '0.1.1', 'status': 'active', 'caseSensitive': True, 'content': 'supplement',
        'supplements': f'{TEST}/CodeSystem/extensions',
        'property': [{'code': 'prop1', 'uri': f'{TEST}/CodeSystem/property1', 'type': 'string'}],
        'concept': [{'code': code} for code in ('code1', 'code2', 'code3', 'code4')] + [
            {'code': 'code5', 'property': [{'code': 'prop1', 'valueString': 'value1'}]}, {'code': 'code6'}]}


def supplement_prop_value_set(with_base_filter=False):
    """valueset-extensions-supplement-prop.json, or with_base_filter -prop-base.json: declares the supplement
    (valueset-supplement) and filters on its property prop1 = value1 (after concept in code4,code5)."""
    filters = [{'property': 'prop1', 'op': '=', 'value': 'value1'}]
    if with_base_filter:
        filters.insert(0, {'property': 'concept', 'op': 'in', 'value': 'code4,code5'})
    name = 'extensions-supplement-prop' + ('-base' if with_base_filter else '')
    return {
        'resourceType': 'ValueSet', 'id': name, 'url': f'{TEST}/ValueSet/{name}', 'version': '5.0.0',
        'status': 'active', 'extension': [{
            'url': 'http://hl7.org/fhir/StructureDefinition/valueset-supplement',
            'valueCanonical': f'{EXTENSIONS_SUPPLEMENT}|0.1.1'}],
        'compose': {'include': [{'system': f'{TEST}/CodeSystem/extensions', 'filter': filters}]}}


class NothingStored:  # pylint: disable=too-few-public-methods
    """A resolver for engine tests with no stored content: every canonical a request doesn't carry is unknown."""
    user = None

    def resolve(self, resource_type, url, version=None, expression=None, **_):
        from core.fhir.resolve import UnresolvedError
        raise UnresolvedError(resource_type, url, version, expression)

    @staticmethod
    def shown_concepts():
        return Q(pk__in=[])  # no stored row


def engine_context(parameters, validating=True):
    """The TxContext the engine builds for a request (core.fhir.engine.operations.context_for), with nothing stored."""
    from core.fhir.engine import operations
    return operations.context_for(parameters, NothingStored(), validating=validating)
