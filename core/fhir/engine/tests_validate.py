"""
Tests for $validate-code (core.fhir.engine.validate), from the HL7 Terminology Ecosystem IG's test cases: each request
as the IG's runner sends it (its resources in tx-resource), through core.fhir.engine.operations as the hooks run it,
against a caller who can see nothing OCL stores. The fixtures are small copies of the IG's own (CC0) test resources.
"""
import time
import unittest
from unittest import mock

from core.fhir import outcomes
from core.fhir.engine import api, ig_fixtures, operations
from core.fhir.engine.context import StoredContent
from core.fhir.engine.validate import validate_code_system, validate_value_set
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import UnresolvedError

TEST = 'http://hl7.org/fhir/test'
SIMPLE = f'{TEST}/CodeSystem/simple'
VERSION = f'{TEST}/CodeSystem/version'
INACTIVE = f'{TEST}/CodeSystem/inactive'
OVERLOAD = f'{TEST}/CodeSystem/overload'
MESSAGE_ID = 'http://hl7.org/fhir/StructureDefinition/operationoutcome-message-id'


def code_system(name, concepts, version='0.1.0', **elements):
    return {'resourceType': 'CodeSystem', 'url': f'{TEST}/CodeSystem/{name}', 'version': version, 'status': 'active',
            'language': 'en', 'caseSensitive': True, 'content': 'complete', 'concept': concepts, **elements}


def value_set(name, *includes, version='5.0.0', exclude=None, **elements):
    compose = {'include': list(includes), **({'exclude': exclude} if exclude else {})}
    return {'resourceType': 'ValueSet', 'url': f'{TEST}/ValueSet/{name}', 'version': version, 'status': 'active',
            'compose': compose, **elements}


def concept(code, display, **elements):
    return {'code': code, 'display': display, **elements}


CS_SIMPLE = ig_fixtures.simple()
CS_VERSION_1 = ig_fixtures.version_code_system('1.0.0')
CS_VERSION_2 = ig_fixtures.version_code_system('1.2.0')
CS_INACTIVE = ig_fixtures.inactive()
CS_MULTI = ig_fixtures.en_multi()
CS_EXTENSIONS = ig_fixtures.extensions()
CS_OVERLOAD_1 = ig_fixtures.overload('1.0.0')
CS_OVERLOAD_2 = ig_fixtures.overload('2.0.0')

VS_SIMPLE_ALL = value_set('simple-all', {'system': SIMPLE})
VS_CHILD_OF = value_set('simple-filter-child-of', {'system': SIMPLE, 'filter': [
    {'property': 'concept', 'op': 'child-of', 'value': 'code2'}]})
VS_VERSION_ALL_1 = value_set('version-all-1', {'system': VERSION, 'version': '1.0.0'}, version='1.1.0')
VS_VERSION_N = value_set('version-n', {'system': VERSION}, version='1.0.0')
VS_VERSION_W = value_set('version-w', {'system': VERSION, 'version': '1.x.x'}, version='1.0.0')
VS_VERSION_W_BAD = value_set('version-w-bad', {'system': VERSION, 'version': '1'}, version='1.0.0')
VS_VERSION_10 = value_set('version', {'system': VERSION, 'version': '1.0.0'}, version='1.0.0')
VS_VERSION_12 = value_set('version', {'system': VERSION, 'version': '1.2.0'}, version='1.2.0')
VS_OVERLOAD_ALL = value_set('overload-all', {'system': OVERLOAD, 'version': '1.0.0'},
                            {'system': OVERLOAD, 'version': '2.0.0'})
VS_OVERLOAD_EXCLUDE = value_set('overload-exclude', {'system': OVERLOAD, 'version': '2.0.0'},
                                exclude=[{'system': OVERLOAD, 'version': '1.0.0'}])
VS_INACTIVE_ALL = value_set('inactive-all', {'system': INACTIVE})

SIMPLE_SUITE = [CS_SIMPLE, VS_SIMPLE_ALL, VS_CHILD_OF]
VERSION_SUITE = [CS_SIMPLE, VS_SIMPLE_ALL, CS_VERSION_1, CS_VERSION_2, VS_VERSION_ALL_1, VS_VERSION_N, VS_VERSION_W,
                 VS_VERSION_W_BAD, VS_VERSION_10, VS_VERSION_12]


class NothingStored:
    """A resolver for a caller who can see nothing OCL stores: every canonical is the request's, or FHIR's own."""
    user = None

    def resolve(self, resource_type, url, version=None, **_):
        raise UnresolvedError(resource_type, url, version)


class StoredValueSet(api.ValueSetProvider):
    """A value set OCL stores, as the stored provider serves one: here, CS_SIMPLE's code1 and code3."""
    url_ = f'{TEST}/ValueSet/stored'

    def __init__(self, context):
        self.context = context

    def url(self):
        return self.url_

    def version(self):
        return '1'

    def members(self, system, code, version=None):
        provider = self.context.code_system(SIMPLE, rules=False).provider
        found = provider.locate(code) if system == SIMPLE and code in ('code1', 'code3') else None
        return [(provider, found, provider.version())] if found is not None else []

    def systems_for_code(self, code):
        return [SIMPLE] if code in ('code1', 'code3') else []

    def expansion(self, params, limit):
        return {'expansion': {'contains': []}}


class StoredValueSetOnly(NothingStored):
    """A resolver for a caller who can see one value set OCL stores."""

    def resolve(self, resource_type, url, version=None, **_):
        if resource_type == 'ValueSet' and url == StoredValueSet.url_:
            return object()
        return super().resolve(resource_type, url, version)


def coding(system, code, display=None, version=None):
    return {key: value for key, value in (
        ('system', system), ('version', version), ('code', code), ('display', display)) if value is not None}


def request(resources, *inputs, headers=None):
    """The IG runner's request: each resource as a tx-resource, then the inputs ((name, value) pairs)."""
    return FhirParameters([('tx-resource', resource) for resource in resources] + list(inputs), headers or {})


def run(operation, resources, *inputs, headers=None, resolver=None):
    """The answer: {name: value} of the output parameters (issues as a list of issue dicts), or the error raised."""
    answer = operations.run(operation, request(resources, *inputs, headers=headers), resolver or NothingStored())
    out = {}
    for item in answer['parameters']:
        value = item.get('resource') or next(value for key, value in item.items() if key.startswith('value'))
        out[item['name']] = value['issue'] if item['name'] == 'issues' else value
    return out


def kinds(answer):
    """Each issue as (severity, tx-issue-type, message id, expression)."""
    return sorted((issue['severity'], issue['details']['coding'][0]['code'],
                   next((ext['valueString'] for ext in issue.get('extension', []) if ext['url'] == MESSAGE_ID), None),
                   tuple(issue.get('expression', ()))) for issue in answer.get('issues', []))


class ValidateValueSetTest(unittest.TestCase):
    def validate(self, resources, *inputs, **kwargs):
        return run(validate_value_set, resources, *inputs, **kwargs)

    def failure(self, resources, *inputs):
        with self.assertRaises(outcomes.FhirError) as raised:
            self.validate(resources, *inputs)
        return raised.exception

    # --- code + system, Coding, CodeableConcept ---
    def test_code_in_the_value_set_is_valid_with_its_version_and_display(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('code', 'code1'), ('system', SIMPLE))
        self.assertEqual(
            {key: answer[key] for key in ('result', 'code', 'system', 'version', 'display')},
            {'result': True, 'code': 'code1', 'system': SIMPLE, 'version': '0.1.0', 'display': 'Display 1'})
        self.assertNotIn('issues', answer)
        self.assertNotIn('message', answer)

    def test_a_coding_and_a_codeable_concept_are_validated_the_same_way(self):
        given = {'coding': [coding(SIMPLE, 'code1')]}
        for name, value in (('coding', coding(SIMPLE, 'code1')), ('codeableConcept', given)):
            with self.subTest(name):
                answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), (name, value))
                self.assertTrue(answer['result'])
                self.assertEqual(answer['display'], 'Display 1')
        self.assertEqual(answer['codeableConcept'], given)

    def test_a_code_not_in_its_code_system_is_invalid_and_not_in_the_value_set(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('coding', coding(SIMPLE, 'code1x')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [
            ('error', 'invalid-code', 'Unknown_Code_in_Version', ('Coding.code',)),
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',))])
        self.assertIn(SIMPLE, answer['message'])
        self.assertNotIn('display', answer)

    def test_a_code_the_value_set_filters_out_is_only_not_in_the_value_set(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_CHILD_OF['url']), ('code', 'code2aI'), ('system', SIMPLE))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('code',))])
        self.assertEqual(answer['display'], 'Display 2aI')
        self.assertIn(f'{SIMPLE}#code2aI', answer['message'])
        self.assertIn('simple-filter-child-of', answer['message'])

    def test_a_codeable_concept_is_valid_when_one_coding_is_and_nothing_is_wrong_with_the_others(self):
        good = {'coding': [coding(f'{TEST}/CodeSystem/simplex', 'code1'), coding(SIMPLE, 'code1')]}
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('codeableConcept', good))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['code'], 'code1')
        self.assertEqual(kinds(answer), [
            ('information', 'this-code-not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one',
             ('CodeableConcept.coding[0].code',)),
            ('warning', 'not-found', 'UNKNOWN_CODESYSTEM_CODING_NOT_CHECKED', ('CodeableConcept.coding[0].system',))])
        self.assertNotIn('x-unknown-system', answer)

        bad = {'coding': [coding(SIMPLE, 'codeXXX'), coding(SIMPLE, 'code3')]}
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('codeableConcept', bad))
        self.assertFalse(answer['result'])  # an unknown code in a known code system is an error
        self.assertEqual(answer['code'], 'code3')

    def test_a_codeable_concept_rests_on_the_coding_that_validated(self):
        concept_ = {'coding': [coding(SIMPLE, 'code1', 'Wrong'), coding(SIMPLE, 'code3', 'Display 3')]}
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('codeableConcept', concept_))
        self.assertFalse(answer['result'])  # an error on any coding makes it false, as for an unknown code
        self.assertEqual((answer['code'], answer['display']), ('code3', 'Display 3'))

    def test_an_unknown_code_system_beside_a_valid_coding_is_a_warning_with_a_version_too(self):
        concept_ = {'coding': [coding(f'{TEST}/CodeSystem/simplex', 'code1', version='2'), coding(SIMPLE, 'code1')]}
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('codeableConcept', concept_))
        self.assertTrue(answer['result'])
        self.assertIn(('warning', 'not-found', 'UNKNOWN_CODESYSTEM_CODING_NOT_CHECKED',
                       ('CodeableConcept.coding[0].system',)), kinds(answer))

    def test_a_codeable_concept_none_of_whose_codings_is_in_the_value_set_says_so(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']),
                               ('codeableConcept', {'coding': [coding(SIMPLE, 'code1x')]}))
        self.assertFalse(answer['result'])
        self.assertNotIn('code', answer)
        self.assertEqual(kinds(answer), [
            ('error', 'invalid-code', 'Unknown_Code_in_Version', ('CodeableConcept.coding[0].code',)),
            ('error', 'not-in-vs', 'TX_GENERAL_CC_ERROR_MESSAGE', ()),
            ('information', 'this-code-not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one',
             ('CodeableConcept.coding[0].code',))])

        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('codeableConcept', {'text': 'Display 1'}))
        self.assertEqual(kinds(answer), [('error', 'not-in-vs', 'TX_GENERAL_CC_ERROR_MESSAGE', ())])

    # --- what can't be validated ---
    def test_a_request_with_nothing_to_validate_is_refused(self):
        for inputs in ([], [('system', SIMPLE)], [('code', 'code1')]):
            with self.subTest(inputs):
                error = self.failure(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), *inputs)
                self.assertEqual(error.status_code, 400)
                self.assertIn('code', error.outcome()['issue'][0]['details']['text'])

    def test_codings_missing_a_system_or_a_code_are_warnings_and_not_valid(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('coding', coding(None, 'code1')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',)),
            ('warning', 'invalid-data', 'Coding_has_no_system__cannot_validate', ('Coding',))])

        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('coding', coding(SIMPLE, None)))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('warning', 'invalid-data', 'Coding_has_no_code', ('Coding',))])
        self.assertIn('no code', answer['message'])

        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']),
                               ('coding', coding(None, None, display='Display 1')))
        self.assertEqual(kinds(answer), [
            ('warning', 'invalid-data', 'Coding_has_no_system_or_code__cannot_validate', ('Coding',))])

    def test_a_relative_system_and_a_value_set_used_as_a_system_are_errors(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('coding', coding('Location1', 'code1')))
        self.assertEqual(answer['x-unknown-system'], 'Location1')
        self.assertEqual(kinds(answer), [
            ('error', 'invalid-data', 'Terminology_TX_System_Relative', ('Coding.system',)),
            ('error', 'not-found', 'UNKNOWN_CODESYSTEM', ('Coding.system',)),
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',))])

        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']),
                               ('coding', coding(VS_SIMPLE_ALL['url'], 'code1')))
        self.assertEqual(kinds(answer), [
            ('error', 'invalid-data', 'Terminology_TX_System_ValueSet2', ('Coding.system',)),
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',))])

    def test_an_unknown_code_system_the_value_set_does_not_name_is_unknown(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('code', 'code1'),
                               ('system', f'{TEST}/CodeSystem/simplex'))
        self.assertEqual(answer['x-unknown-system'], f'{TEST}/CodeSystem/simplex')
        self.assertEqual(kinds(answer), [
            ('error', 'not-found', 'UNKNOWN_CODESYSTEM', ('system',)),
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('code',))])

    def test_an_unknown_code_system_the_value_set_includes_decides_the_answer(self):
        unknown = f'{TEST}/CodeSystem/simpleX'
        vs = value_set('unknown-system', {'system': unknown})
        answer = self.validate([CS_SIMPLE, vs], ('url', vs['url']), ('code', 'code1'), ('system', unknown))
        self.assertFalse(answer['result'])
        self.assertEqual(answer['x-caused-by-unknown-system'], unknown)
        self.assertEqual(kinds(answer), [('error', 'not-found', 'UNKNOWN_CODESYSTEM', ('system',))])

    def test_an_unknown_value_set_fails_the_request(self):
        error = self.failure(SIMPLE_SUITE, ('url', f'{TEST}/ValueSet/simple-allX'), ('code', 'code1'),
                             ('system', SIMPLE))
        self.assertEqual(error.status_code // 100, 4)
        issue = error.outcome()['issue'][0]
        self.assertEqual(issue['details']['coding'][0]['code'], 'not-found')
        self.assertIn('simple-allX', issue['details']['text'])

    def test_a_missing_import_makes_the_answer_false_without_failing_the_request(self):
        vs = value_set('simple-import-bad', {'valueSet': [f'{TEST}/ValueSet/simple-filter-isaX']})
        answer = self.validate([CS_SIMPLE, vs], ('url', vs['url']),
                               ('codeableConcept', {'coding': [coding(SIMPLE, 'code1')]}))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'not-found', 'Unable_to_resolve_value_Set_', ())])
        self.assertIn('simple-filter-isaX', answer['message'])

    # --- inferSystem ---
    def test_infer_system_finds_the_one_code_system_with_the_code(self):
        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('code', 'code1'), ('inferSystem', True))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['system'], SIMPLE)

        answer = self.validate(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('code', 'code1x'), ('inferSystem', True))
        self.assertNotIn('system', answer)
        self.assertEqual(kinds(answer), [
            ('error', 'cannot-infer', 'UNABLE_TO_INFER_CODESYSTEM', ('code',)),
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('code',))])

    def test_infer_system_reports_a_code_in_two_code_systems_as_ambiguous(self):
        cs1 = code_system('simple1', [concept('code1', 'Display 1')])
        cs2 = code_system('simple2', [concept('code1', 'Display 1')])
        vs = value_set('combination', {'system': cs1['url']}, {'system': cs2['url']})
        answer = self.validate([cs1, cs2, vs], ('url', vs['url']), ('code', 'code1'), ('inferSystem', True))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'cannot-infer', 'Unable_to_resolve_system__value_set_has_multiple_matches', ('code',)),
                      kinds(answer))

    def test_infer_system_with_an_unknown_code_system_in_the_value_set_fails_the_request(self):
        vs = value_set('infer-unknown-system', {'system': SIMPLE}, {'system': f'{TEST}/CodeSystem/simpleX'})
        error = self.failure([CS_SIMPLE, vs], ('url', vs['url']), ('code', 'code1'), ('inferSystem', True))
        self.assertIn('simpleX', error.outcome()['issue'][0]['details']['text'])

    # --- displays ---
    def test_a_wrong_display_is_an_error_or_with_lenient_display_validation_a_warning(self):
        inputs = (('url', VS_VERSION_ALL_1['url']), ('code', 'code1'), ('system', VERSION), ('display', 'Display 1X'))
        answer = self.validate(VERSION_SUITE, *inputs)
        self.assertFalse(answer['result'])
        self.assertEqual(answer['display'], 'Display 1 (1.0)')
        self.assertEqual(kinds(answer), [
            ('error', 'invalid-display', 'Display_Name_for__should_be_one_of__instead_of', ('display',))])
        self.assertIn('Display 1X', answer['message'])

        answer = self.validate(VERSION_SUITE, *inputs, ('lenient-display-validation', True))
        self.assertTrue(answer['result'])
        self.assertEqual(kinds(answer), [
            ('warning', 'invalid-display', 'Display_Name_for__should_be_one_of__instead_of', ('display',))])

    def test_a_display_differing_only_in_spaces_has_its_own_issue(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_ALL_1['url']), ('code', 'code1'),
                               ('system', VERSION), ('display', 'Display  1 (1.0)'))
        self.assertEqual(kinds(answer), [
            ('error', 'invalid-display', 'Display_Name_WS_for__should_be_one_of__instead_of', ('display',))])

    def test_a_display_must_be_in_the_languages_asked_for(self):
        vs = value_set('en-multi', {'system': CS_MULTI['url']})
        given = ('coding', coding(CS_MULTI['url'], 'code1', 'Anzeige 1'))
        answer = self.validate([CS_MULTI, vs], ('url', vs['url']), given, ('displayLanguage', 'de'))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['display'], 'Anzeige 1')

        answer = self.validate([CS_MULTI, vs], ('url', vs['url']), given, ('displayLanguage', 'en'))
        self.assertFalse(answer['result'])
        self.assertEqual(answer['display'], 'Display 1')

        answer = self.validate([CS_MULTI, vs], ('url', vs['url']), given, headers={'Accept-Language': 'en'})
        self.assertFalse(answer['result'])

    def test_a_display_when_the_language_asked_for_has_none_is_a_note_or_an_error(self):
        vs = value_set('en-multi', {'system': CS_MULTI['url']})
        answer = self.validate([CS_MULTI, vs], ('url', vs['url']), ('displayLanguage', 'de'),
                               ('coding', coding(CS_MULTI['url'], 'code2', 'Alternate Display 2')))
        self.assertTrue(answer['result'])
        self.assertEqual(kinds(answer), [
            ('information', 'invalid-display', 'NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_OK', ('Coding.display',))])

        answer = self.validate([CS_MULTI, vs], ('url', vs['url']), ('displayLanguage', 'de'),
                               ('coding', coding(CS_MULTI['url'], 'code2', 'XDisplay 2')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [
            ('error', 'invalid-display', 'NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_ERR', ('Coding.display',))])

    # --- versions ---
    def test_a_coding_of_an_unknown_version_against_the_default_version(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_SIMPLE_ALL['url']),
                               ('coding', coding(SIMPLE, 'code1', version='1.0.0')))
        self.assertFalse(answer['result'])
        self.assertEqual((answer['version'], answer['x-caused-by-unknown-system']), ('0.1.0', f'{SIMPLE}|1.0.0'))
        self.assertEqual(kinds(answer), [
            ('error', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION', ('Coding.system',)),
            ('warning', 'vs-invalid', 'VALUESET_VALUE_MISMATCH_DEFAULT', ('Coding.version',))])

    def test_a_coding_of_another_version_than_the_value_set_names(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_10['url']), ('valueSetVersion', '1.2.0'),
                               ('coding', coding(VERSION, 'code1', version='1.0.0')))
        self.assertFalse(answer['result'])
        self.assertEqual((answer['version'], answer['display']), ('1.2.0', 'Display 1 (1.2)'))
        self.assertEqual(kinds(answer), [('error', 'vs-invalid', 'VALUESET_VALUE_MISMATCH', ('Coding.version',))])

    def test_value_set_version_picks_the_value_set_and_an_unknown_one_fails(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_10['url']), ('valueSetVersion', '1.0.0'),
                               ('coding', coding(VERSION, 'code1')))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['version'], '1.0.0')
        error = self.failure(VERSION_SUITE, ('url', VS_VERSION_10['url']), ('valueSetVersion', '2.4.0'),
                             ('coding', coding(VERSION, 'code1')))
        self.assertIn('2.4.0', error.outcome()['issue'][0]['details']['text'])

    def test_a_wildcard_version_takes_the_coding_version_and_a_partial_one_is_unknown(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_W['url']),
                               ('coding', coding(VERSION, 'code1', version='1.0.0')))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['version'], '1.0.0')

        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_W_BAD['url']), ('coding', coding(VERSION, 'code1')))
        self.assertFalse(answer['result'])
        self.assertEqual(answer['x-caused-by-unknown-system'], f'{VERSION}|1')
        self.assertEqual(kinds(answer), [('error', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION', ('Coding.system',))])

    def test_system_version_is_a_default_force_system_version_overrides(self):
        default = ('system-version', f'{VERSION}|1.0.0')
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_N['url']), ('coding', coding(VERSION, 'code1')),
                               default)
        self.assertEqual(answer['version'], '1.0.0')
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_N['url']),
                               ('coding', coding(VERSION, 'code1', version='2.4.0')), default)
        self.assertIn(('error', 'vs-invalid', 'VALUESET_VALUE_MISMATCH_CHANGED', ('Coding.version',)), kinds(answer))

        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_10['url']), ('valueSetVersion', '1.2.0'),
                               ('coding', coding(VERSION, 'code1', version='1.0.0')),
                               ('force-system-version', f'{VERSION}|1.0.x'))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['version'], '1.0.0')

    def test_check_system_version_that_disagrees_is_an_error(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_W['url']), ('coding', coding(VERSION, 'code1')),
                               ('check-system-version', f'{VERSION}|1.0.x'))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'version-error', 'VALUESET_VERSION_CHECK', ('Coding.version',))])
        self.assertIn('1.0.x', answer['message'])

    def test_a_code_in_two_versions_is_checked_against_its_display_else_the_newest(self):
        resources = [CS_OVERLOAD_1, CS_OVERLOAD_2, VS_OVERLOAD_ALL]
        url = ('url', VS_OVERLOAD_ALL['url'])
        self.assertEqual(self.validate(resources, url, ('coding', coding(OVERLOAD, 'code1')))['version'], '2.0.0')
        self.assertEqual(self.validate(resources, url, ('coding', coding(OVERLOAD, 'code3')))['version'], '1.0.0')
        answer = self.validate(resources, url, ('coding', coding(OVERLOAD, 'code2', 'Display 2')))
        self.assertEqual((answer['result'], answer['version']), (True, '1.0.0'))
        answer = self.validate(resources, url, ('coding', coding(OVERLOAD, 'code2', 'Display Two')))
        self.assertEqual((answer['result'], answer['version'], answer['display']), (False, '2.0.0', 'Display #2'))

    def test_an_exclude_of_one_version_removes_the_code_from_the_others(self):
        resources = [CS_OVERLOAD_1, CS_OVERLOAD_2, VS_OVERLOAD_EXCLUDE]
        url = ('url', VS_OVERLOAD_EXCLUDE['url'])
        self.assertFalse(self.validate(resources, url, ('coding', coding(OVERLOAD, 'code1')))['result'])
        self.assertTrue(self.validate(resources, url, ('coding', coding(OVERLOAD, 'code4')))['result'])

    # --- status, selectability, case, fragments ---
    def test_an_inactive_code_is_valid_with_a_warning_unless_active_only(self):
        resources = [CS_INACTIVE, VS_INACTIVE_ALL]
        answer = self.validate(resources, ('url', VS_INACTIVE_ALL['url']), ('coding', coding(INACTIVE, 'codeRetired')))
        self.assertTrue(answer['result'])
        self.assertEqual((answer['inactive'], answer['status']), (True, 'retired'))
        self.assertEqual(kinds(answer), [('warning', 'code-comment', 'INACTIVE_CONCEPT_FOUND', ('Coding',))])
        self.assertIn('retired', answer['message'])

        answer = self.validate(resources, ('url', VS_INACTIVE_ALL['url']), ('activeOnly', True),
                               ('coding', coding(INACTIVE, 'codeInactive')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [
            ('error', 'code-rule', 'STATUS_CODE_WARNING_CODE', ('Coding.code',)),
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',)),
            ('warning', 'code-comment', 'INACTIVE_CONCEPT_FOUND', ('Coding',))])

    def test_a_value_set_without_inactive_codes_says_why_one_is_out(self):
        vs = value_set('inactive-all-active', {'system': INACTIVE})
        vs['compose']['inactive'] = False
        answer = self.validate([CS_INACTIVE, vs], ('url', vs['url']), ('coding', coding(INACTIVE, 'codeInactive')))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'code-rule', 'STATUS_CODE_WARNING_CODE', ('Coding.code',)), kinds(answer))

    def test_a_not_selectable_code_is_refused_only_when_abstract_is_false(self):
        cs = ig_fixtures.not_selectable('prop')
        vs = value_set('notSelectable-all', {'system': cs['url']})
        given = ('coding', coding(cs['url'], 'codeNS'))
        self.assertTrue(self.validate([cs, vs], ('url', vs['url']), given)['result'])
        self.assertTrue(self.validate([cs, vs], ('url', vs['url']), given, ('abstract', True))['result'])
        answer = self.validate([cs, vs], ('url', vs['url']), given, ('abstract', False))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [
            ('error', 'code-rule', 'ABSTRACT_CODE_NOT_ALLOWED', ('Coding.code',)),
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',))])

    def test_a_concept_the_value_set_deprecates_is_a_warning_that_does_not_make_the_message(self):
        cs = code_system('draft', [concept('code2', 'Display 2')], status='draft')
        vs = value_set('deprecating', {'system': cs['url'], 'concept': [{'code': 'code2', 'extension': [{
            'url': 'http://hl7.org/fhir/StructureDefinition/valueset-deprecated', 'valueCode': 'true'}]}]})
        answer = self.validate([cs, vs], ('url', vs['url']), ('coding', coding(cs['url'], 'code2')))
        self.assertTrue(answer['result'])
        self.assertEqual(kinds(answer), [
            ('information', 'status-check', 'MSG_DRAFT_SRC_STATUS', ()),
            ('warning', 'code-comment', 'CONCEPT_DEPRECATED_IN_VALUESET', ('Coding.code',))])
        self.assertEqual(
            next(issue for issue in answer['issues'] if issue['severity'] == 'warning')['details']['text'],
            f"The presence of the concept 'code2' in the system '{cs['url']}' in the value set {vs['url']}|5.0.0 is "
            f"marked with a status of deprecated and its use should be reviewed")
        self.assertNotIn('message', answer)

    def test_a_withdrawn_value_set_imported_is_noted(self):
        cs = code_system('deprecated', [concept('code1', 'Display 1')], extension=[{
            'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status',
            'valueCode': 'deprecated'}])
        withdrawn = value_set('withdrawn', {'system': cs['url']}, extension=[{
            'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status',
            'valueCode': 'withdrawn'}])
        importing = value_set('not-withdrawn', {'valueSet': [withdrawn['url']]})
        answer = self.validate([cs, withdrawn, importing], ('url', importing['url']),
                               ('coding', coding(cs['url'], 'code1')))
        self.assertTrue(answer['result'])
        self.assertEqual(kinds(answer), [('information', 'status-check', 'MSG_DEPRECATED', ()),
                                         ('information', 'status-check', 'MSG_WITHDRAWN', ())])

    def test_a_code_in_another_case_is_valid_in_a_case_insensitive_code_system(self):
        cs = ig_fixtures.case_insensitive()
        vs = value_set('case-insensitive', {'system': cs['url']})
        answer = self.validate([cs, vs], ('url', vs['url']), ('coding', coding(cs['url'], 'CODE1')))
        self.assertTrue(answer['result'])
        self.assertEqual((answer['code'], answer['normalized-code']), ('CODE1', 'code1'))
        self.assertEqual(kinds(answer), [('information', 'code-rule', 'CODE_CASE_DIFFERENCE', ('Coding.code',))])
        self.assertNotIn('message', answer)

    def test_a_code_a_fragment_does_not_have_is_accepted_with_a_warning(self):
        cs = code_system('fragment', [concept('code1', 'Display 1')], content='fragment')
        vs = value_set('fragment', {'system': cs['url']})
        answer = self.validate([cs, vs], ('url', vs['url']), ('coding', coding(cs['url'], 'code1x')))
        self.assertTrue(answer['result'])
        self.assertEqual(kinds(answer), [('warning', 'invalid-code', 'UNKNOWN_CODE_IN_FRAGMENT', ('Coding.code',))])
        self.assertNotIn('message', answer)

    def test_membership_only_checks_only_membership(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_SIMPLE_ALL['url']), ('valueset-membership-only', True),
                               ('codeableConcept', {'coding': [coding(SIMPLE, 'xxxx', 'nonsense')]}))
        self.assertEqual(kinds(answer), [
            ('error', 'not-in-vs', 'TX_GENERAL_CC_ERROR_MESSAGE', ()),
            ('information', 'this-code-not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one',
             ('CodeableConcept.coding[0].code',))])

    def test_a_value_set_that_imports_one_ocl_stores(self):
        carried = value_set('imports-stored', {'valueSet': [StoredValueSet.url_]})
        with mock.patch.object(StoredContent, 'value_set_provider',
                               staticmethod(lambda stored, context: StoredValueSet(context))):
            answer = self.validate([CS_SIMPLE, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code3')),
                                   resolver=StoredValueSetOnly())
            self.assertEqual((answer['result'], answer['display']), (True, 'Display 3'))
            answer = self.validate([CS_SIMPLE, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code3')),
                                   ('check-system-version', f'{SIMPLE}|9.9'), resolver=StoredValueSetOnly())
            self.assertEqual(kinds(answer), [('error', 'version-error', 'VALUESET_VERSION_CHECK', ('Coding.version',))])
            answer = self.validate([CS_SIMPLE, carried], ('url', carried['url']), ('coding', coding(SIMPLE, 'code2')),
                                   resolver=StoredValueSetOnly())
            self.assertFalse(answer['result'])
            self.assertEqual(kinds(answer), [
                ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',)),
                ('warning', 'code-comment', 'INACTIVE_CONCEPT_FOUND', ('Coding',))])

    def test_a_coding_that_is_not_a_coding_is_refused(self):
        for name, value in (('codeableConcept', {'coding': [None]}), ('codeableConcept', {'coding': 'code1'}),
                            ('codeableConcept', {'coding': False}), ('codeableConcept', {'coding': {}}),
                            ('codeableConcept', {'coding': None}),
                            ('coding', {'system': SIMPLE, 'code': 7})):
            with self.subTest(value):
                error = self.failure(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), (name, value))
                self.assertEqual(error.status_code, 400)

    def test_a_fragment_is_accepted_only_where_the_value_set_includes_it(self):
        fragment = code_system('fragment', [concept('code1', 'Display 1')], content='fragment')
        answer = self.validate(SIMPLE_SUITE + [fragment], ('url', VS_SIMPLE_ALL['url']),
                               ('coding', coding(fragment['url'], 'code1x')))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',)),
                      kinds(answer))

    def test_a_default_version_the_coding_does_not_name_is_not_its_error(self):
        vs = value_set('version-1-and-2', {'system': VERSION, 'version': '1.0.0'},
                       {'system': VERSION, 'version': '2.0.0'})
        answer = self.validate([CS_VERSION_1, vs], ('url', vs['url']), ('coding', coding(VERSION, 'code1')),
                               ('system-version', f'{VERSION}|2.0.0'))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['version'], '1.0.0')

    def test_a_fragment_is_not_accepted_where_the_version_included_is_unknown(self):
        fragment = code_system('fragment', [concept('code1', 'Display 1')], content='fragment', version='1')
        vs = value_set('fragment-pinned', {'system': fragment['url'], 'version': '2'})
        answer = self.validate([fragment, vs], ('url', vs['url']), ('coding', coding(fragment['url'], 'codeX')))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION', ('Coding.system',)), kinds(answer))

    def test_a_code_an_enumeration_of_a_fragment_does_not_list_is_not_in_the_value_set(self):
        fragment = code_system('fragment', [concept('code1', 'Display 1')], content='fragment')
        vs = value_set('fragment-enumerated', {'system': fragment['url'], 'concept': [{'code': 'code1'}]})
        answer = self.validate([fragment, vs], ('url', vs['url']), ('coding', coding(fragment['url'], 'codeX')))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',)),
                      kinds(answer))

    def test_a_missing_import_two_levels_down_says_why(self):
        inner = value_set('inner', {'valueSet': [f'{TEST}/ValueSet/missing']})
        outer = value_set('outer', {'valueSet': [inner['url']]})
        answer = self.validate([CS_SIMPLE, inner, outer], ('url', outer['url']), ('coding', coding(SIMPLE, 'code1')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'not-found', 'Unable_to_resolve_value_Set_', ())])

    def test_a_newer_fragment_does_not_stand_in_for_the_version_the_value_set_names(self):
        old = ig_fixtures.version_code_system('1.0.0')
        old['content'] = 'not-present'
        newer = ig_fixtures.version_code_system('1.2.0')
        newer['content'] = 'fragment'
        answer = self.validate([old, newer, VS_VERSION_ALL_1], ('url', VS_VERSION_ALL_1['url']),
                               ('coding', coding(VERSION, 'codeX')))
        self.assertFalse(answer['result'])
        self.assertNotIn('UNKNOWN_CODE_IN_FRAGMENT', [kind[2] for kind in kinds(answer)])

    def test_a_pinned_fragment_does_not_accept_a_coding_of_another_version(self):
        pinned = ig_fixtures.version_code_system('1.0.0')
        pinned['content'], pinned['concept'] = 'fragment', [concept('code2', 'Display 2 (1.0)')]
        vs = value_set('fragment-pinned-1', {'system': VERSION, 'version': '1.0.0'})
        answer = self.validate([pinned, CS_VERSION_2, vs], ('url', vs['url']),
                               ('coding', coding(VERSION, 'code1', version='1.2.0')))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'vs-invalid', 'VALUESET_VALUE_MISMATCH', ('Coding.version',)), kinds(answer))

    def test_a_fragment_of_the_codings_version_decides_whatever_the_order_of_imports(self):
        def fragment(version):
            resource = ig_fixtures.version_code_system(version)
            resource['content'], resource['concept'] = 'fragment', [concept('code2', 'Display 2')]
            return resource
        imports = [value_set(f'imports-{version}', {'system': VERSION, 'version': version})
                   for version in ('1.0.0', '1.2.0')]
        for order in (imports, imports[::-1]):
            outer = value_set('outer', *({'valueSet': [item['url']]} for item in order))
            answer = self.validate([fragment('1.0.0'), fragment('1.2.0'), *imports, outer], ('url', outer['url']),
                                   ('coding', coding(VERSION, 'codeX', version='1.2.0')))
            self.assertTrue(answer['result'])
            self.assertEqual(kinds(answer), [('warning', 'invalid-code', 'UNKNOWN_CODE_IN_FRAGMENT', ('Coding.code',))])

    def test_a_global_supplement_of_the_code_system_is_refused_whatever_version_the_coding_gives(self):
        supplement = code_system('version-de', [{'code': 'code1', 'designation': [
            {'language': 'de', 'value': 'Code eins'}]}], version='1', content='supplement',
            supplements=f'{VERSION}|1.2.0', extension=[{
                'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global', 'valueBoolean': True}])
        error = self.failure(VERSION_SUITE + [supplement], ('url', VS_VERSION_N['url']),
                             ('coding', coding(VERSION, 'code1', version='1.x.x')))
        self.assertEqual(error.status_code // 100, 4)

    def test_a_global_supplement_of_a_release_the_coding_was_weighed_against_is_refused(self):
        supplement = code_system('overload-de', [{'code': 'code1', 'designation': [
            {'language': 'de', 'value': 'Code eins'}]}], version='1', content='supplement',
            supplements=f'{OVERLOAD}|1.0.0', extension=[{
                'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global', 'valueBoolean': True}])
        error = self.failure([CS_OVERLOAD_1, CS_OVERLOAD_2, VS_OVERLOAD_ALL, supplement],
                             ('url', VS_OVERLOAD_ALL['url']), ('coding', coding(OVERLOAD, 'code1', 'Code eins')))
        self.assertEqual(error.status_code // 100, 4)

    def test_a_global_supplement_of_a_release_the_coding_does_not_name_does_not_refuse_it(self):
        supplement = code_system('overload-de', [{'code': 'code1', 'designation': [
            {'language': 'de', 'value': 'Code eins'}]}], version='1', content='supplement',
            supplements=f'{OVERLOAD}|1.0.0', extension=[{
                'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global', 'valueBoolean': True}])
        imports = [value_set(f'overload-{version}', {'system': OVERLOAD, 'version': version})
                   for version in ('1.0.0', '2.0.0')]
        outer = value_set('overload-imports', *({'valueSet': [item['url']]} for item in imports))
        answer = self.validate([CS_OVERLOAD_1, CS_OVERLOAD_2, *imports, outer, supplement], ('url', outer['url']),
                               ('coding', coding(OVERLOAD, 'code1', version='2.0.0')))
        self.assertEqual((answer['result'], answer['version']), (True, '2.0.0'))

    def test_an_unknown_code_system_the_value_set_includes_keeps_the_codings_version(self):
        unknown = f'{TEST}/CodeSystem/simpleX'
        vs = value_set('unknown-system', {'system': unknown})
        answer = self.validate([vs], ('url', vs['url']), ('coding', coding(unknown, 'code1', version='1')))
        self.assertIn(('error', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION_NONE', ('Coding.system',)), kinds(answer))

    def test_a_newer_version_the_value_set_does_not_use_does_not_count(self):
        newer = ig_fixtures.version_code_system('1.2.0')
        newer['content'] = 'not-present'
        answer = self.validate([CS_VERSION_1, newer, VS_VERSION_ALL_1], ('url', VS_VERSION_ALL_1['url']),
                               ('coding', coding(VERSION, 'code1')))
        self.assertEqual((answer['result'], answer['version']), (True, '1.0.0'))

    def test_active_only_takes_the_version_in_which_the_code_is_active(self):
        old = ig_fixtures.version_code_system('1.0.0')
        new = ig_fixtures.version_code_system('1.2.0')
        new['concept'][0]['property'] = [{'code': 'status', 'valueCode': 'retired'}]
        vs = value_set('version-both', {'system': VERSION, 'version': '1.0.0'}, {'system': VERSION, 'version': '1.2.0'})
        answer = self.validate([old, new, vs], ('url', vs['url']), ('activeOnly', True),
                               ('coding', coding(VERSION, 'code1')))
        self.assertEqual((answer['result'], answer['version']), (True, '1.0.0'))

    def test_check_system_version_applies_to_the_version_used_for_the_coding(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_W['url']),
                               ('coding', coding(VERSION, 'code1', version='1.0.0')),
                               ('check-system-version', f'{VERSION}|1.2.0'))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'version-error', 'VALUESET_VERSION_CHECK', ('Coding.version',))])

    def test_an_unknown_version_a_version_rule_names_is_reported_as_that_version(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_N['url']), ('coding', coding(VERSION, 'code1')),
                               ('force-system-version', f'{VERSION}|9.0.0'))
        self.assertFalse(answer['result'])
        self.assertEqual(answer['x-caused-by-unknown-system'], f'{VERSION}|9.0.0')
        self.assertIn('9.0.0', answer['message'])

    def test_default_valueset_version_names_the_value_set_version(self):
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_10['url']), ('coding', coding(VERSION, 'code1')),
                               ('default-valueset-version', f"{VS_VERSION_10['url']}|1.0.0"))
        self.assertEqual((answer['result'], answer['version']), (True, '1.0.0'))
        answer = self.validate(VERSION_SUITE, ('url', VS_VERSION_10['url']), ('valueSetVersion', '1.2.0'),
                               ('coding', coding(VERSION, 'code1')),
                               ('default-valueset-version', f"{VS_VERSION_10['url']}|1.0.0"))
        self.assertEqual(answer['version'], '1.2.0')

    def test_an_imported_value_set_keeps_its_code_system_version(self):
        inner = value_set('inner', {'system': VERSION, 'version': '1.0.0'})
        outer = value_set('outer', {'valueSet': [inner['url']]})
        answer = self.validate(VERSION_SUITE + [inner, outer], ('url', outer['url']),
                               ('coding', coding(VERSION, 'code1', version='1.2.0')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'vs-invalid', 'VALUESET_VALUE_MISMATCH', ('Coding.version',))])

    def test_membership_only_still_leaves_out_inactive_codes_when_active_only(self):
        answer = self.validate([CS_INACTIVE, VS_INACTIVE_ALL], ('url', VS_INACTIVE_ALL['url']),
                               ('valueset-membership-only', True), ('activeOnly', True),
                               ('coding', coding(INACTIVE, 'codeRetired')))
        self.assertFalse(answer['result'])

    def test_without_a_value_set_each_coding_is_validated_in_its_code_system(self):
        answer = self.validate(SIMPLE_SUITE, ('code', 'code1'), ('system', SIMPLE))
        self.assertEqual((answer['result'], answer['display']), (True, 'Display 1'))
        answer = self.validate(SIMPLE_SUITE, ('code', 'code2'), ('system', SIMPLE), ('activeOnly', True))
        self.assertFalse(answer['result'])
        self.assertIn(('error', 'code-rule', 'STATUS_CODE_WARNING_CODE', ('code',)), kinds(answer))

    def test_a_request_past_its_deadline_is_too_costly(self):
        token = operations.BATCH_DEADLINE.set(time.monotonic() - 1)
        try:
            error = self.failure(SIMPLE_SUITE, ('url', VS_SIMPLE_ALL['url']), ('coding', coding(SIMPLE, 'code1')))
        finally:
            operations.BATCH_DEADLINE.reset(token)
        self.assertEqual(error.status_code, 422)
        self.assertEqual(error.outcome()['issue'][0]['details']['coding'][0]['code'], 'too-costly')

    def test_a_stored_member_with_no_version_does_not_refuse_a_supplement_of_another(self):
        class Unreleased(StoredValueSet):
            def members(self, system, code, version=None):
                return [(provider, found, None) for provider, found, _ in super().members(system, code, version)]
        supplement = code_system('simple-de', [{'code': 'code3', 'designation': [
            {'language': 'de', 'value': 'Code drei'}]}], version='1', content='supplement',
            supplements=f'{SIMPLE}|9', extension=[{
                'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global', 'valueBoolean': True}])
        carried = value_set('imports-stored', {'valueSet': [StoredValueSet.url_]})
        with mock.patch.object(StoredContent, 'value_set_provider',
                               staticmethod(lambda stored, context: Unreleased(context))):
            answer = self.validate([CS_SIMPLE, carried, supplement], ('url', carried['url']),
                                   ('coding', coding(SIMPLE, 'code3')), resolver=StoredValueSetOnly())
        self.assertTrue(answer['result'])

    def test_a_contained_value_set_is_found_by_its_id(self):
        inline = {'resourceType': 'ValueSet', 'status': 'active',
                  'contained': [value_set('inner', {'system': SIMPLE, 'concept': [{'code': 'code1'}]}) | {'id': 'vs1'}],
                  'compose': {'include': [{'valueSet': ['#vs1']}]}}
        answer = self.validate([CS_SIMPLE], ('valueSet', inline), ('coding', coding(SIMPLE, 'code1')))
        self.assertTrue(answer['result'])
        answer = self.validate([CS_SIMPLE], ('valueSet', inline), ('coding', coding(SIMPLE, 'code3')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [
            ('error', 'not-in-vs', 'None_of_the_provided_codes_are_in_the_value_set_one', ('Coding.code',))])


class ValidateCodeSystemTest(unittest.TestCase):
    def validate(self, resources, *inputs):
        return run(validate_code_system, resources, *inputs)

    def test_a_code_in_the_code_system_is_valid(self):
        answer = self.validate([CS_SIMPLE], ('url', SIMPLE), ('code', 'code1'))
        self.assertEqual((answer['result'], answer['version'], answer['display']), (True, '0.1.0', 'Display 1'))

    def test_a_code_not_in_the_code_system_is_invalid_not_an_error(self):
        answer = self.validate([CS_SIMPLE], ('url', SIMPLE), ('code', 'code1x'))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'invalid-code', 'Unknown_Code_in_Version', ('code',))])
        self.assertIn('0.1.0', answer['message'])

    def test_a_code_with_no_code_system_is_refused(self):
        with self.assertRaises(outcomes.FhirError) as raised:
            self.validate([CS_SIMPLE], ('code', 'code1'))
        self.assertEqual(raised.exception.status_code, 400)

    def test_a_coding_names_its_own_code_system(self):
        answer = self.validate([CS_SIMPLE], ('coding', coding(SIMPLE, 'code2')))
        self.assertTrue(answer['result'])
        self.assertEqual((answer['inactive'], answer['status']), (True, 'retired'))

    def test_a_deprecated_concept_is_valid_with_a_warning(self):
        answer = self.validate([CS_EXTENSIONS], ('url', CS_EXTENSIONS['url']), ('code', 'code5'))
        self.assertTrue(answer['result'])
        self.assertEqual(answer['status'], 'deprecated')
        self.assertEqual(kinds(answer), [('warning', 'code-comment', 'DEPRECATED_CONCEPT_FOUND', ('code',))])

    def test_an_inactive_display_is_an_error_or_with_lenient_display_validation_a_warning(self):
        inputs = (('url', CS_EXTENSIONS['url']), ('code', 'code2'), ('display', '2nd Code'))
        expected = "'2nd Code' is no longer considered a correct display for code 'code2' (status = withdrawn). The " \
                   "correct display is 'Display 2'"
        answer = self.validate([CS_EXTENSIONS], *inputs)
        self.assertFalse(answer['result'])
        self.assertEqual(answer['message'], expected)
        answer = self.validate([CS_EXTENSIONS], *inputs, ('lenient-display-validation', True))
        self.assertTrue(answer['result'])
        self.assertEqual(kinds(answer), [('warning', 'display-comment', 'INACTIVE_DISPLAY_FOUND', ('display',))])

    def test_a_coding_of_another_code_system_than_the_one_named_is_an_error(self):
        answer = self.validate([CS_SIMPLE, CS_INACTIVE], ('url', SIMPLE), ('coding', coding(INACTIVE, 'codeActive')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'invalid-data', None, ('Coding.system',))])

    def test_the_version_validated_against_is_the_one_the_request_names(self):
        answer = self.validate([CS_VERSION_1, CS_VERSION_2], ('url', VERSION), ('version', '1.0.0'),
                               ('coding', coding(VERSION, 'code1', version='1.2.0')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'invalid-data', None, ('Coding.version',))])
        answer = self.validate([CS_VERSION_1, CS_VERSION_2], ('version', '1.0.0'), ('coding', coding(VERSION, 'code1')))
        self.assertEqual((answer['result'], answer['display']), (True, 'Display 1 (1.0)'))

    def test_force_system_version_that_overrides_the_version_named_is_reported(self):
        answer = self.validate([CS_VERSION_1, CS_VERSION_2], ('url', VERSION), ('version', '1.0.0'), ('code', 'code1'),
                               ('force-system-version', f'{VERSION}|1.2.0'))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'vs-invalid', 'VALUESET_VALUE_MISMATCH_CHANGED', ('version',))])

    def test_the_exact_version_named_wins_over_a_codings_wildcard(self):
        newer = ig_fixtures.version_code_system('1.2.0')
        newer['concept'].append(concept('code9', 'Display 9 (1.2)'))
        answer = self.validate([CS_VERSION_1, newer], ('url', VERSION), ('version', '1.0.0'),
                               ('coding', coding(VERSION, 'code9', version='1.x.x')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'invalid-code', 'Unknown_Code_in_Version', ('Coding.code',))])

    def test_a_global_supplement_of_another_version_does_not_refuse_the_request(self):
        supplement = code_system('version-de', [{'code': 'code1', 'designation': [
            {'language': 'de', 'value': 'Code eins'}]}], version='1', content='supplement',
            supplements=f'{VERSION}|1.2.0', extension=[{
                'url': 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global', 'valueBoolean': True}])
        answer = self.validate([CS_VERSION_1, CS_VERSION_2, supplement], ('url', VERSION), ('version', '1.0.0'),
                               ('code', 'code1'))
        self.assertTrue(answer['result'])

    def test_a_codings_narrower_wildcard_stands_under_a_wildcard_named(self):
        newer = ig_fixtures.version_code_system('1.2.0')
        newer['concept'].append(concept('code9', 'Display 9 (1.2)'))
        answer = self.validate([newer], ('url', VERSION), ('version', '1.x.x'),
                               ('coding', coding(VERSION, 'code9', version='1.0.x')))
        self.assertFalse(answer['result'])  # no release is both
        self.assertEqual(kinds(answer), [('error', 'invalid-data', None, ('Coding.version',))])
        for named, given in (('1.x.x', '1.0.x'), ('1.0.x', '1.x.x')):
            with self.subTest(named=named, given=given):
                answer = self.validate([CS_VERSION_1, newer], ('url', VERSION), ('version', named),
                                       ('coding', coding(VERSION, 'code9', version=given)))
                self.assertEqual((answer['result'], answer['version']), (False, '1.0.0'))

    def test_a_wildcard_version_names_the_newest_release_it_matches(self):
        answer = self.validate([CS_VERSION_1, CS_VERSION_2], ('url', VERSION), ('version', '1.x.x'), ('code', 'code1'))
        self.assertEqual((answer['result'], answer['version']), (True, '1.2.0'))

    def test_check_system_version_that_disagrees_is_an_error(self):
        answer = self.validate([CS_VERSION_1, CS_VERSION_2], ('url', VERSION), ('version', '1.0.0'), ('code', 'code1'),
                               ('check-system-version', f'{VERSION}|1.2.0'))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'version-error', 'VALUESET_VERSION_CHECK', ('version',))])

    def test_an_inline_code_system_is_the_one_validated_against(self):
        answer = self.validate([], ('codeSystem', CS_SIMPLE), ('code', 'code1'))
        self.assertEqual((answer['result'], answer['system']), (True, SIMPLE))

    def test_a_supplement_is_not_a_code_system(self):
        supplement = code_system('supplement', [concept('code1', 'Display 1')], version='0.1.1', content='supplement',
                                 supplements=CS_EXTENSIONS['url'])
        answer = self.validate([CS_EXTENSIONS, supplement], ('coding', coding(supplement['url'], 'code1')))
        self.assertFalse(answer['result'])
        self.assertEqual(kinds(answer), [('error', 'invalid-data', 'CODESYSTEM_CS_NO_SUPPLEMENT', ('Coding.system',))])


if __name__ == '__main__':
    unittest.main()


class ImportedSupplementTest(unittest.TestCase):
    """A supplement a value set names (valueset-supplement) would be used when it's imported, too."""

    def test_a_supplement_an_imported_value_set_names_is_refused(self):
        supplement = {'resourceType': 'CodeSystem', 'url': f'{TEST}/CodeSystem/simple-supplement', 'version': '1',
                      'status': 'active', 'content': 'supplement', 'supplements': SIMPLE,
                      'concept': [{'code': 'code1', 'designation': [{'language': 'de', 'value': 'Anzeige 1'}]}]}
        child = {'resourceType': 'ValueSet', 'url': f'{TEST}/ValueSet/child', 'status': 'active',
                 'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/valueset-supplement',
                                'valueCanonical': supplement['url']}],
                 'compose': {'include': [{'system': SIMPLE}]}}
        parent = {'resourceType': 'ValueSet', 'url': f'{TEST}/ValueSet/parent', 'status': 'active',
                  'compose': {'include': [{'valueSet': [child['url']]}]}}
        with self.assertRaises(outcomes.FhirError) as raised:
            run(validate_value_set, [CS_SIMPLE, supplement, child, parent], ('url', parent['url']),
                ('system', SIMPLE), ('code', 'code1'))
        self.assertEqual(raised.exception.issue.code, 'not-supported')
        without = {**child, 'extension': []}
        answer = run(validate_value_set, [CS_SIMPLE, supplement, without, parent], ('url', parent['url']),
                     ('system', SIMPLE), ('code', 'code1'))
        self.assertIs(answer['result'], True)
