"""
Tests for the engine's inputs (core.fhir.engine.params): each input the operations read, typed, from a POSTed
Parameters resource or a GET query alike; a malformed one names itself; the version parameters by code system; and
the display language by the HL7 Terminology Ecosystem IG's precedence (parameter, then the value set's
valueset-expansion-parameter, then Accept-Language, then ValueSet.language).
"""
import unittest

from core.fhir.engine.outcome import Issue
from core.fhir.engine.params import ParameterError, TxParameters, VersionRules, value_set_parameters
from core.fhir.parameters import FhirParameters

SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
EXPANSION_PARAMETER = 'http://hl7.org/fhir/StructureDefinition/valueset-expansion-parameter'


def inputs(*items, headers=None, validating=True):
    return TxParameters(FhirParameters(list(items), headers), validating)


def language_value_set(display_language=None, language=None):
    value_set = {'resourceType': 'ValueSet', 'compose': {'include': [{'system': SIMPLE}]}}
    if display_language:
        value_set['compose']['extension'] = [{'url': EXPANSION_PARAMETER, 'extension': [
            {'url': 'name', 'valueCode': 'displayLanguage'}, {'url': 'value', 'valueCode': display_language}]}]
    if language:
        value_set['language'] = language
    return value_set


class NulTest(unittest.TestCase):
    def test_a_nul_character_is_refused_but_in_a_code(self):
        for name, value in (('version', '1\x00'), ('url', 'http://x|%00'), ('system-version', f'{SIMPLE}|\x00'),
                            ('coding', {'code': 'a', 'system': SIMPLE, 'version': '\x00'}), ('coding', 'x\x00|a'),
                            ('codeableConcept', {'coding': [{'code': 'a'}, {'code': 'b', 'system': '\x00'}]})):
            with self.subTest(name, value=value), self.assertRaises(ParameterError) as raised:
                inputs((name, value))
            self.assertEqual(raised.exception.name, name)
        for name, value in (('code', 'a\x00'), ('coding', {'code': 'a\x00', 'system': SIMPLE}), ('coding', 'x|a\x00')):
            with self.subTest(name, value=value):
                inputs((name, value))


class InputsTest(unittest.TestCase):
    def test_what_is_validated(self):
        coding = {'system': SIMPLE, 'code': 'code1', 'display': 'Display 1'}
        concept = {'coding': [coding], 'text': 'x'}
        params = inputs(('url', 'http://hl7.org/fhir/test/ValueSet/simple-all'), ('valueSetVersion', '5.0.0'),
                        ('code', 'code1'), ('system', SIMPLE), ('version', '0.1.0'), ('systemVersion', '1.0.0'),
                        ('display', 'Display 1'), ('coding', coding), ('codeableConcept', concept))
        self.assertEqual((params.url, params.value_set_version, params.code, params.system, params.version,
                          params.system_version, params.display),
                         ('http://hl7.org/fhir/test/ValueSet/simple-all', '5.0.0', 'code1', SIMPLE, '0.1.0', '1.0.0',
                          'Display 1'))
        self.assertEqual((params.coding, params.codeable_concept), (coding, concept))
        self.assertIsNone(params.value_set)

    def test_a_get_coding_token(self):
        self.assertEqual(inputs(('coding', f'{SIMPLE}|code1')).coding, {'system': SIMPLE, 'code': 'code1'})
        self.assertEqual(inputs(('coding', 'code1')).coding, {'code': 'code1'})

    def test_flags(self):
        params = inputs(('inferSystem', True), ('activeOnly', 'TRUE'), ('lenient-display-validation', 'false'),
                        ('valueset-membership-only', True), ('includeDesignations', 'true'),
                        ('includeDefinition', False), ('excludeNested', 'true'))
        self.assertEqual((params.infer_system, params.active_only, params.lenient_display_validation,
                          params.membership_only, params.include_designations, params.include_definition,
                          params.exclude_nested), (True, True, False, True, True, False, True))
        empty = inputs()
        self.assertEqual((empty.infer_system, empty.active_only, empty.include_designations), (False, False, False))

    def test_abstract_is_none_unless_given(self):
        self.assertIsNone(inputs().abstract)
        self.assertFalse(inputs(('abstract', False)).abstract)
        self.assertTrue(inputs(('abstract', 'true')).abstract)

    def test_paging_text_and_repeats(self):
        params = inputs(('count', 10), ('offset', '0'), ('filter', 'disp'), ('designation', 'urn:ietf:bcp:47|de'),
                        ('designation', 'de-CH'), ('property', 'definition'), ('property', '*'))
        self.assertEqual((params.count, params.offset, params.filter), (10, 0, 'disp'))
        self.assertEqual(params.designations, ['urn:ietf:bcp:47|de', 'de-CH'])
        self.assertEqual(params.properties, ['definition', '*'])
        self.assertIsNone(inputs().count)

    def test_the_resources_given_inline(self):
        value_set = {'resourceType': 'ValueSet', 'url': 'http://example.org/vs'}
        code_system = {'resourceType': 'CodeSystem', 'url': SIMPLE}
        params = inputs(('valueSet', value_set), ('codeSystem', code_system))
        self.assertEqual((params.value_set, params.code_system), (value_set, code_system))

    def test_a_malformed_input_names_itself(self):
        for item in (('activeOnly', 'yes'), ('count', '-1'), ('count', True), ('offset', 'x'), ('code', 5),
                     ('valueSet', 'http://example.org/vs'), ('coding', 7), ('coding', {'code': 5}),
                     ('codeableConcept', 'x'), ('designation', 3), ('system-version', 'no-version'),
                     ('default-valueset-version', 'http://example.org/vs')):
            with self.subTest(item):
                with self.assertRaises(ParameterError) as raised:
                    inputs(item)
                self.assertEqual(raised.exception.name, item[0])

    def test_what_was_given(self):
        params = inputs(('url', 'http://x'), ('tx-resource', {'resourceType': 'CodeSystem'}), ('count', 5),
                        ('displayLanguage', 'de'), ('valueSet', {'resourceType': 'ValueSet'}))
        self.assertEqual(params.given(), [('url', 'http://x'), ('count', 5), ('displayLanguage', 'de')])

    def test_headers(self):
        self.assertEqual(inputs(headers={'Accept-Language': 'de'}).headers, {'Accept-Language': 'de'})


class VersionRulesTest(unittest.TestCase):
    def test_each_rule_by_code_system(self):
        params = inputs(('system-version', f'{SIMPLE}|1.0.0'), ('check-system-version', 'http://x|1.0.x'),
                        ('force-system-version', 'http://y|2.0.0'))
        rules = params.version_rules
        self.assertEqual((rules.default, rules.check, rules.force),
                         ({SIMPLE: '1.0.0'}, {'http://x': '1.0.x'}, {'http://y': '2.0.0'}))
        self.assertEqual(rules.given('default', SIMPLE), f'{SIMPLE}|1.0.0')
        self.assertEqual(rules.given('check', 'http://x'), 'http://x|1.0.x')
        self.assertIsNone(rules.given('force', SIMPLE))
        self.assertEqual(rules.name('check'), 'check-system-version')
        self.assertTrue(rules)
        self.assertFalse(VersionRules())

    def test_the_first_for_a_code_system_stands(self):
        rules = inputs(('system-version', f'{SIMPLE}|1.0.0'), ('system-version', f'{SIMPLE}|2.0.0')).version_rules
        self.assertEqual(rules.default, {SIMPLE: '1.0.0'})

    def test_default_value_set_versions(self):
        params = inputs(('default-valueset-version', 'http://example.org/vs|3.0.0'))
        self.assertEqual(params.default_value_set_versions, {'http://example.org/vs': '3.0.0'})


class LanguagesTest(unittest.TestCase):
    def test_the_parameter_first(self):
        params = inputs(('displayLanguage', 'en,it,*'), headers={'Accept-Language': 'es'})
        self.assertEqual(params.working_languages(language_value_set('it', 'zh')).codes(), ['en', 'it'])

    def test_then_the_value_set_s_expansion_parameter(self):
        params = inputs(headers={'Accept-Language': 'es'})
        self.assertEqual(params.working_languages(language_value_set('it', 'zh')).codes(), ['it'])

    def test_then_the_header(self):
        params = inputs(headers={'Accept-Language': 'es'})
        self.assertEqual(params.working_languages(language_value_set(language='zh')).codes(), ['es'])

    def test_then_the_value_set_s_language(self):
        self.assertEqual(inputs().working_languages(language_value_set(language='zh')).codes(), ['zh'])
        self.assertIsNone(inputs().working_languages(language_value_set()))
        self.assertIsNone(inputs().working_languages())

    def test_the_wildcard_is_on_for_an_expansion_and_off_for_validation(self):
        self.assertTrue(inputs(('displayLanguage', 'de'), validating=False).working_languages().wildcard)
        self.assertFalse(inputs(('displayLanguage', 'de')).working_languages().wildcard)
        self.assertFalse(inputs(('displayLanguage', 'de,*;q=0'), validating=False).working_languages().wildcard)

    def test_an_invalid_display_language_fails_the_request_as_the_ig_words_it(self):
        with self.assertRaises(Issue) as raised:
            inputs(('displayLanguage', '-'))
        issue = raised.exception
        self.assertEqual((issue.severity, issue.code, issue.tx_issue_type, issue.message, issue.message_id,
                          issue.status),
                         ('error', 'processing', 'invalid-display', "Invalid displayLanguage: '-'",
                          'INVALID_DISPLAY_NAME', 400))

    def test_a_parameter_with_only_the_wildcard_still_decides(self):
        params = inputs(('displayLanguage', '*;q=1,en;q=0'), headers={'Accept-Language': 'en'})
        languages = params.working_languages()
        self.assertEqual((languages.codes(), languages.wildcard, languages.takes('en'), languages.takes('fr')),
                         ([], True, False, True))

    def test_an_invalid_header_is_left_out(self):
        self.assertIsNone(inputs(headers={'Accept-Language': ';;'}).working_languages())


class ValueSetParametersTest(unittest.TestCase):
    def test_from_the_compose_or_the_value_set(self):
        value_set = language_value_set('it')
        value_set['compose']['extension'].append({'url': EXPANSION_PARAMETER, 'extension': [
            {'url': 'name', 'valueCode': 'versionsMatch'}, {'url': 'value', 'valueString': 'false'}]})
        value_set['extension'] = [{
            'url': 'http://hl7.org/fhir/tools/StructureDefinition/valueset-expansion-parameter',
            'extension': [{'url': 'name', 'valueCode': 'activeOnly'}, {'url': 'value', 'valueBoolean': True}]}]
        self.assertEqual(value_set_parameters(value_set),
                         [('displayLanguage', 'it'), ('versionsMatch', 'false'), ('activeOnly', True)])
        self.assertEqual(value_set_parameters(None), [])
        unnamed = {'extension': [{'url': EXPANSION_PARAMETER, 'extension': [
            {'url': 'name', 'valueCoding': {'code': 'count'}}, {'url': 'value', 'valueInteger': 1}]}]}
        self.assertEqual(value_set_parameters(unnamed), [])  # a name is text


if __name__ == '__main__':
    unittest.main()
