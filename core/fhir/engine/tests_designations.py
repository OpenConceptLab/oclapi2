"""
Tests for a concept's designations (core.fhir.engine.designations): the display for the languages asked, and whether a
display given to $validate-code is valid, as the HL7 Terminology Ecosystem IG's language2 cases have it (a display in
no stated language fits any language; when the languages asked have none, the display in another language is noted,
not refused), with whitespace and inactive designations told apart.
"""
import unittest

from core.fhir.engine import ig_fixtures
from core.fhir.engine.codesystem import InMemoryCodeSystem
from core.fhir.engine.designations import DesignationUse, Designations, token_matches
from core.fhir.engine.api import Designation
from core.fhir.engine.languages import Languages
from core.fhir.engine.resources import TxResource


def designations(resource, code='code1', value_set_concept=None, value_set_language=None):
    provider = InMemoryCodeSystem(TxResource(resource))
    return Designations(provider, provider.locate(code), value_set_concept, value_set_language)


def check(variant, text, languages=None, code='code1'):
    found = designations(ig_fixtures.display_languages(variant), code)
    return found.check_display(text, Languages.parse(languages) if languages else None)


class CheckDisplayTest(unittest.TestCase):
    def test_right(self):
        """language2's validation-right-* cases."""
        for variant, text, languages in (('ende', 'Anzeige1', 'de'), ('none', 'Code1', 'de'), ('en', 'Code1', 'en'),
                                         ('ende-N', 'Code1', 'en'), ('ende', 'Code1', 'en'), ('none', 'Code1', 'en'),
                                         ('en', 'Code1', None), ('ende-N', 'Code1', None), ('ende', 'Code1', None),
                                         ('none', 'Code1', None)):
            with self.subTest(f'{variant} {text} {languages}'):
                self.assertEqual(check(variant, text, languages).kind, 'ok')

    def test_right_but_not_in_the_languages_asked(self):
        """validation-right-de-en, -de-ende-N: no German display, the English one given: noted, valid."""
        for variant in ('en', 'ende-N'):
            with self.subTest(variant):
                found = check(variant, 'Code1', 'de')
                self.assertEqual((found.kind, found.valid, found.languages), ('lang-none-ok', ['Code1'], ['de']))

    def test_wrong_and_no_display_in_the_languages_asked(self):
        """validation-wrong-de-en, -de-ende-N."""
        for variant in ('en', 'ende-N'):
            with self.subTest(variant):
                found = check(variant, 'XCode1', 'de')
                self.assertEqual((found.kind, found.valid, found.languages), ('lang-none-wrong', ['Code1'], ['de']))

    def test_wrong(self):
        """validation-wrong-*: the valid displays in the languages asked, or in every language, with theirs."""
        for variant, languages, valid, named in (
                ('ende', 'de', ['Anzeige1'], ['de']), ('none', 'de', ['Code1'], ['de']),
                ('en', 'en', ['Code1'], ['en']), ('ende-N', 'en', ['Code1'], ['en']), ('ende', 'en', ['Code1'], ['en']),
                ('none', 'en', ['Code1'], ['en']), ('en', None, ['Code1'], ['en']), ('ende-N', None, ['Code1'], ['en']),
                ('ende', None, ['Code1', 'Anzeige1'], ['en', 'de']), ('none', None, ['Code1'], [])):
            with self.subTest(f'{variant} {languages}'):
                found = check(variant, 'XCode1', languages)
                self.assertEqual((found.kind, found.valid, found.languages), ('wrong', valid, named))

    def test_a_display_in_another_language_than_the_one_asked(self):
        self.assertEqual(check('ende', 'Code1', 'de').kind, 'wrong')

    def test_case_is_ignored(self):
        self.assertEqual(check('en', 'code1').kind, 'ok')

    def test_spaces_are_told_apart(self):
        found = check('en', ' Code1  ')
        self.assertEqual((found.kind, found.valid), ('whitespace', ['Code1']))
        self.assertEqual(designations(ig_fixtures.version_code_system()).check_display('Display  1 (1.0)', None).kind,
                         'whitespace')

    def test_an_inactive_designation(self):
        found = designations(ig_fixtures.statuses(), 'withdrawn').check_display('Alt', None)
        self.assertEqual((found.kind, found.status, found.valid, found.designation.value),
                         ('inactive', 'withdrawn', ['Withdrawn'], 'Alt'))

    def test_the_value_set_s_own_display_and_designations_count(self):
        found = designations(ig_fixtures.display_languages('en'), value_set_concept={
            'code': 'code1', 'display': 'Mein Code', 'designation': [{'language': 'fr', 'value': 'Mon code'}]},
            value_set_language='de')
        self.assertEqual(found.check_display('Mein Code', Languages.parse('de')).kind, 'ok')
        self.assertEqual(found.check_display('Mon code', None).kind, 'ok')
        self.assertEqual(found.all[-2:], [Designation(False, 'active', 'de', None, 'Mein Code', [], False),
                                          Designation(False, 'active', 'fr', None, 'Mon code', [], False)])

    def test_a_language_ruled_out_is_never_valid_nor_chosen(self):
        found = designations(ig_fixtures.display_languages('en'))
        rejecting = Languages.parse('de;q=1,en;q=0,*;q=0.1')
        self.assertIsNone(found.display_for(rejecting))
        self.assertEqual(found.check_display('Code1', rejecting).kind, 'wrong')

    def test_only_the_wildcard_and_a_language_ruled_out(self):
        found = designations(ig_fixtures.display_languages('en'))
        self.assertIsNone(found.display_for(Languages.parse('*;q=1,en;q=0')))
        self.assertEqual(found.display_for(Languages.parse('*')), 'Code1')

    def test_the_wildcard_makes_every_language_count(self):
        self.assertEqual(check('ende', 'Code1', 'de,*').kind, 'ok')


class DisplayForTest(unittest.TestCase):
    def test_the_display_without_languages(self):
        self.assertEqual(designations(ig_fixtures.display_languages('ende')).display_for(None), 'Code1')

    def test_the_best_for_the_languages(self):
        found = designations(ig_fixtures.display_languages('ende'))
        self.assertEqual(found.display_for(Languages.parse('de')), 'Anzeige1')
        self.assertEqual(found.display_for(Languages.parse('fr,de')), 'Anzeige1')
        self.assertIsNone(found.display_for(Languages.parse('fr')))
        self.assertEqual(found.display_for(Languages.parse('fr', wildcard=True)), 'Code1')

    def test_a_longer_tag_for_a_language(self):
        found = designations(ig_fixtures.simple(), 'code2')
        self.assertEqual(found.display_for(Languages.parse('de')), 'Anzeige 2')

    def test_the_value_set_s_display_first_without_languages(self):
        found = designations(ig_fixtures.display_languages('en'),
                             value_set_concept={'code': 'code1', 'display': 'Mine'})
        self.assertEqual(found.display_for(None), 'Mine')

    def test_an_inactive_designation_is_never_chosen(self):
        resource = ig_fixtures.statuses()
        resource['language'] = 'en'
        self.assertIsNone(designations(resource, 'withdrawn').display_for(Languages.parse('de')))

    def test_a_display_in_no_stated_language_fits_any(self):
        found = designations(ig_fixtures.display_languages('none'))
        self.assertEqual(found.display_for(Languages.parse('de')), 'Code1')


class TokenTest(unittest.TestCase):
    def test_a_token_matches_a_language_or_a_use_exactly(self):
        german = Designation(False, 'active', 'de-CH', None, 'Anzeige 2', [])
        used = Designation(False, 'active', 'en', {'system': 'http://snomed.info/sct', 'code': '900000000000013009'},
                           'Synonym', [])
        self.assertTrue(token_matches('de-CH', german))
        self.assertTrue(token_matches('urn:ietf:bcp:47|de-CH', german))
        self.assertFalse(token_matches('de', german))
        self.assertFalse(token_matches('urn:ietf:bcp:47|de', german))
        self.assertTrue(token_matches('900000000000013009', used))
        self.assertTrue(token_matches('http://snomed.info/sct|900000000000013009', used))
        self.assertFalse(token_matches('http://other|900000000000013009', used))

    def test_uses(self):
        self.assertEqual(DesignationUse.DISPLAY['code'], 'display')
        self.assertEqual(DesignationUse.PREFERRED_FOR_LANGUAGE['code'], 'preferredForLanguage')


if __name__ == '__main__':
    unittest.main()
