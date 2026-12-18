"""
Tests for the engine's messages (core.fhir.engine.messages): each message, with the values of an HL7 Terminology
Ecosystem IG test case, contains every fragment that test's expected response asks of it (the runner matches
fragments, ignoring case, when no externals file is given), and the messages the IG gives word for word are those
words.
"""
import unittest

from core.fhir.engine.messages import MESSAGES, issue, text
from core.fhir.engine.outcome import Issue

SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
VERSION = 'http://hl7.org/fhir/test/CodeSystem/version'

# (message key, its values, the fragments the IG's expected response asks for), from the IG's test cases
FRAGMENTS = [
    ('ABSTRACT_CODE_NOT_ALLOWED',
     {'system': 'http://hl7.org/fhir/test/CodeSystem/notSelectable-prop', 'code': 'codeNS'},
     ['http://hl7.org/fhir/test/CodeSystem/notSelectable-prop#codeNS', 'abstract']),
    ('CODESYSTEM_CS_NO_SUPPLEMENT', {'canonical': 'http://hl7.org/fhir/test/CodeSystem/supplement|0.1.1'},
     ['http://hl7.org/fhir/test/CodeSystem/supplement|0.1.1']),
    ('CODE_CASE_DIFFERENCE', {'code': 'CODE1', 'correct': 'code1', 'system': 'http://hl7.org/fhir/test/CodeSystem/'
                              'case-insensitive', 'version': '0.1.0'},
     ['CODE1', 'code1', 'http://hl7.org/fhir/test/CodeSystem/case-insensitive', '0.1.0', 'insensitive']),
    ('DEPRECATED_CONCEPT_FOUND', {'code': 'code5', 'status': 'deprecated'}, ['code5', 'deprecated']),
    ('Display_Name_WS_for__should_be_one_of__instead_of',
     {'display': 'Display  1 (1.0)', 'system': VERSION, 'code': 'code1', 'valid': ['Display 1 (1.0)']},
     ['Display  1 (1.0)']),
    ('Display_Name_for__should_be_one_of__instead_of',
     {'display': 'ectenoot', 'system': 'http://hl7.org/fhir/test/CodeSystem/extensions', 'code': 'code1',
      'valid': ['Display 1', 'Mein erster Code'], 'languages': ['en', 'de']},
     ['ectenoot', 'Display 1', 'Mein erster Code', 'http://hl7.org/fhir/test/CodeSystem/extensions#code1', 'en',
      'de']),
    ('INACTIVE_CONCEPT_FOUND', {'code': 'codeInactive', 'status': 'inactive'}, ['codeInactive', 'inactive']),
    ('INACTIVE_CONCEPT_FOUND', {'code': 'code2', 'status': 'retired'}, ['code2', 'retired']),
    ('MSG_DEPRECATED', {'resource': 'CodeSystem', 'canonical': 'http://hl7.org/fhir/test/CodeSystem/deprecated|0.1.0'},
     ['http://hl7.org/fhir/test/CodeSystem/deprecated|0.1.0']),
    ('MSG_DRAFT_SRC_STATUS', {'resource': 'CodeSystem', 'canonical': 'http://hl7.org/fhir/test/CodeSystem/draft|0.1.0'},
     ['http://hl7.org/fhir/test/CodeSystem/draft|0.1.0']),
    ('MSG_EXPERIMENTAL', {'resource': 'CodeSystem',
                          'canonical': 'http://hl7.org/fhir/test/CodeSystem/experimental|0.1.0'},
     ['http://hl7.org/fhir/test/CodeSystem/experimental|0.1.0']),
    ('MSG_WITHDRAWN', {'resource': 'ValueSet', 'canonical': 'http://hl7.org/fhir/test/ValueSet/withdrawn|5.0.0'},
     ['http://hl7.org/fhir/test/ValueSet/withdrawn|5.0.0']),
    ('NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_ERR',
     {'display': 'XCode1', 'languages': ['de'], 'valid': ['Code1'],
      'system': 'http://hl7.org/fhir/test/CodeSystem/lang-en', 'code': 'code1'},
     ['XCode1', 'de', 'Code1', 'http://hl7.org/fhir/test/CodeSystem/lang-en#code1']),
    ('NO_VALID_DISPLAY_FOUND_NONE_FOR_LANG_OK',
     {'display': 'Code1', 'languages': ['de'], 'system': 'http://hl7.org/fhir/test/CodeSystem/lang-en',
      'code': 'code1'},
     ['de', 'Code1', 'http://hl7.org/fhir/test/CodeSystem/lang-en#code1']),
    ('None_of_the_provided_codes_are_in_the_value_set_one',
     {'system': SIMPLE, 'code': 'code2aI',
      'value_set': 'http://hl7.org/fhir/test/ValueSet/simple-filter-child-of|5.0.0'},
     [f'{SIMPLE}#code2aI', 'http://hl7.org/fhir/test/ValueSet/simple-filter-child-of', '5.0.0']),
    ('STATUS_CODE_WARNING_CODE', {'code': 'codeInactive'}, ['codeInactive']),
    ('TX_GENERAL_CC_ERROR_MESSAGE', {'value_set': 'http://hl7.org/fhir/test/ValueSet/simple-all|5.0.0'},
     ['http://hl7.org/fhir/test/ValueSet/simple-all', '5.0.0']),
    ('Terminology_TX_System_ValueSet2', {'system': 'http://hl7.org/fhir/test/ValueSet/simple-all'},
     ['http://hl7.org/fhir/test/ValueSet/simple-all']),
    ('UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE', {'system': SIMPLE, 'property': 'concept', 'op': 'is-a'},
     [SIMPLE, 'concept', 'is-a']),
    ('UNABLE_TO_INFER_CODESYSTEM', {'code': 'code1x', 'value_set': 'http://hl7.org/fhir/test/ValueSet/simple-all'},
     ['code1x', 'http://hl7.org/fhir/test/ValueSet/simple-all']),
    ('UNABLE_TO_INFER_CODESYSTEM_UNKNOWN_SYSTEM', {'system': 'http://hl7.org/fhir/test/CodeSystem/simpleX'},
     ['http://hl7.org/fhir/test/CodeSystem/simpleX']),
    ('UNKNOWN_CODESYSTEM', {'system': 'Location1'}, ['Location1']),
    ('UNKNOWN_CODESYSTEM_CODING_NOT_CHECKED', {'system': 'http://hl7.org/fhir/test/CodeSystem/simplex'},
     ['http://hl7.org/fhir/test/CodeSystem/simplex']),
    ('UNKNOWN_CODESYSTEM_VERSION', {'system': VERSION, 'version': '1', 'known': ['1.0.0', '1.2.0']},
     [VERSION, '1', '1.0.0', '1.2.0']),
    ('UNKNOWN_CODESYSTEM_VERSION_EXP', {'system': VERSION, 'version': '1', 'known': ['1.0.0', '1.2.0']},
     [VERSION, '1']),
    ('UNKNOWN_CODESYSTEM_VERSION_NONE', {'system': 'http://hl7.org/fhir/test/CodeSystem/simpleXX',
                                         'version': '1.0.4234'},
     ['http://hl7.org/fhir/test/CodeSystem/simpleXX', '1.0.4234']),
    ('UNKNOWN_CODE_IN_FRAGMENT', {'code': 'code1x', 'system': 'http://hl7.org/fhir/test/CodeSystem/fragment',
                                  'version': '0.1.0'},
     ['code1x', 'http://hl7.org/fhir/test/CodeSystem/fragment', '0.1.0', 'fragment']),
    ('Unable_to_resolve_system__value_set_has_multiple_matches',
     {'code': 'code1', 'value_set': 'http://hl7.org/fhir/test/ValueSet/combination|5.0.0',
      'systems': ['http://hl7.org/fhir/test/CodeSystem/simple1', 'http://hl7.org/fhir/test/CodeSystem/simple2']},
     ['code1', 'http://hl7.org/fhir/test/ValueSet/combination', '5.0.0', 'http://hl7.org/fhir/test/CodeSystem/simple1',
      'http://hl7.org/fhir/test/CodeSystem/simple2']),
    ('Unable_to_resolve_value_Set_', {'value_set': 'http://hl7.org/fhir/test/ValueSet/version|2.4.0'},
     ['http://hl7.org/fhir/test/ValueSet/version', '2.4.0']),
    ('Unknown_Code_in', {'code': 'code4', 'system': 'http://hl7.org/fhir/test/CodeSystem/noversion'},
     ['code4', 'http://hl7.org/fhir/test/CodeSystem/noversion']),
    ('Unknown_Code_in_Version', {'code': 'code1x', 'system': SIMPLE, 'version': '0.1.0'}, ['code1x', SIMPLE, '0.1.0']),
    ('VALUESET_CIRCULAR_REFERENCE', {'value_set': '#vs1'}, ['vs1']),
    ('VALUESET_MODIFIER_EXTENSION_UNKNOWN', {'url': 'http://hl7.org/fhir/test/StructureDefinition/unknown-filter-'
                                                    'modifier'},
     ['http://hl7.org/fhir/test/StructureDefinition/unknown-filter-modifier']),
    ('VALUESET_SUPPLEMENT_MISSING', {'supplement': 'http://hl7.org/fhir/test/CodeSystem/supplementX'},
     ['supplement', 'http://hl7.org/fhir/test/CodeSystem/supplementX']),
    ('VALUESET_VALUE_MISMATCH', {'system': VERSION, 'version': '1.0.0', 'used': '1.2.0'}, [VERSION, '1.2.0', '1.0.0']),
    ('VALUESET_VALUE_MISMATCH_CHANGED', {'system': VERSION, 'version': '2.4.0', 'used': '1.0.0', 'rule': '1.0.x'},
     [VERSION, '1.0.x', '1.0.0', '2.4.0']),
    ('VALUESET_VALUE_MISMATCH_DEFAULT', {'system': SIMPLE, 'version': '1.0.0', 'used': '0.1.0'},
     [SIMPLE, '0.1.0', '1.0.0']),
    ('VALUESET_VERSION_CHECK', {'system': VERSION, 'version': '1.2.0', 'check': '1.0.x'}, ['1.2.0', VERSION, '1.0.x']),
    ('OCL_VS_EXP_VERSION_CHECK', {'system': VERSION, 'version': '1.2.0'}, ['1.2.0', VERSION]),
    ('VS_EXP_IMPORT_UNK_PINNED', {'value_set': 'http://hl7.org/fhir/test/ValueSet/vs-version', 'version': '3.0.0'},
     ['3.0.0']),
    ('Coding_has_no_code', {}, ['no code']),
]

# Messages the IG's expected responses give word for word: (key, values, the text)
LITERAL = [
    ('CONCEPT_DEPRECATED_IN_VALUESET',
     {'code': 'code2', 'system': 'http://hl7.org/fhir/test/CodeSystem/draft',
      'value_set': 'http://hl7.org/fhir/test/ValueSet/deprecating|5.0.0', 'status': 'deprecated'},
     "The presence of the concept 'code2' in the system 'http://hl7.org/fhir/test/CodeSystem/draft' in the value set "
     "http://hl7.org/fhir/test/ValueSet/deprecating|5.0.0 is marked with a status of deprecated and its use should be "
     "reviewed"),
    ('INACTIVE_DISPLAY_FOUND', {'display': '2nd Code', 'code': 'code2', 'status': 'withdrawn', 'correct': 'Display 2'},
     "'2nd Code' is no longer considered a correct display for code 'code2' (status = withdrawn). The correct display "
     "is 'Display 2'"),
    ('INVALID_DISPLAY_NAME', {'value': '-'}, "Invalid displayLanguage: '-'"),
    ('VALUESET_SUPPLEMENT_MISSING', {'supplement': 'http://hl7.org/fhir/test/CodeSystem/supplement-X'},
     'Required supplement not found: http://hl7.org/fhir/test/CodeSystem/supplement-X'),
    ('no_code_to_validate', {},
     'Unable to find code to validate (looked for coding | codeableConcept | code+system | code+inferSystem in '
     'parameters'),
]


class MessagesTest(unittest.TestCase):
    def test_each_message_holds_the_fragments_the_ig_asks_for(self):
        for key, values, fragments in FRAGMENTS:
            with self.subTest(key):
                written = text(key, **values).lower()
                missing = [fragment for fragment in fragments if fragment.lower() not in written]
                self.assertEqual(missing, [], text(key, **values))

    def test_the_messages_the_ig_words_are_its_words(self):
        for key, values, expected in LITERAL:
            with self.subTest(key):
                self.assertEqual(text(key, **values), expected)

    def test_every_message_is_ocl_s_own_and_needs_its_values(self):
        for key, message in MESSAGES.items():
            with self.subTest(key):
                if message.fields:
                    with self.assertRaises(KeyError):
                        text(key)
                self.assertTrue(message.template.strip())

    def test_an_unknown_message(self):
        with self.assertRaises(KeyError):
            text('NOT_A_MESSAGE')

    def test_a_list_reads_as_a_list(self):
        self.assertIn("1.0.0, 1.2.0", text('UNKNOWN_CODESYSTEM_VERSION', system=VERSION, version='3',
                                          known=['1.0.0', '1.2.0']))

    def test_an_issue_with_its_message_id(self):
        made = issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM', expression='Coding.system',
                     system='http://example.org/x')
        self.assertIsInstance(made, Issue)
        self.assertEqual((made.message_id, made.expression, made.status),
                         ('UNKNOWN_CODESYSTEM', ['Coding.system'], 422))
        self.assertEqual(made.message, text('UNKNOWN_CODESYSTEM', system='http://example.org/x'))
        self.assertEqual(issue('error', 'too-costly', 'too-costly', 'VALUESET_TOO_COSTLY', http_status=422,
                               value_set='http://x', limit=10).tx_issue_type, 'too-costly')

    def test_a_status_value_is_the_message_s(self):
        made = issue('warning', 'business-rule', 'code-comment', 'INACTIVE_CONCEPT_FOUND', http_status=400,
                     code='code2', status='retired')
        self.assertEqual((made.status, made.message),
                         (400, text('INACTIVE_CONCEPT_FOUND', code='code2', status='retired')))
        self.assertIn('retired', made.message)

    def test_a_message_the_ig_gives_no_id_carries_none(self):
        self.assertIsNone(issue('error', 'invalid', 'invalid-data', 'no_code_to_validate').message_id)
        self.assertEqual(issue('warning', 'invalid', 'invalid-data', 'Coding_has_no_code').message_id,
                         'Coding_has_no_code')

    def test_unknown_codes_sort_after_not_in_the_value_set(self):
        """The runner sorts issues by their text where severity, code and expression tie: the IG's expected files put
        None_of_the_provided_codes_are_in_the_value_set_one before an unknown code."""
        not_in = text('None_of_the_provided_codes_are_in_the_value_set_one', system=SIMPLE, code='code1x',
                      value_set='http://hl7.org/fhir/test/ValueSet/simple-all|5.0.0')
        for key in ('Unknown_Code_in', 'Unknown_Code_in_Version'):
            with self.subTest(key):
                self.assertLess(not_in, text(key, code='code1x', system=SIMPLE, version='0.1.0'))


if __name__ == '__main__':
    unittest.main()
