"""
Tests for display languages (core.fhir.engine.languages): a displayLanguage or Accept-Language value read as the HL7
Terminology Ecosystem IG's language cases send them (weights, the wildcard on or off, an invalid tag), and which
language tags a requested language takes (RFC 4647 basic filtering: de takes de-CH).
"""
import unittest

from core.fhir.engine.languages import Language, LanguageError, Languages, is_valid_tag


class ParseTest(unittest.TestCase):
    def test_one_language(self):
        languages = Languages.parse('de')
        self.assertEqual(languages.codes(), ['de'])
        self.assertFalse(languages.wildcard)
        self.assertEqual(languages.text, 'de')

    def test_the_wildcard_s_default_is_the_caller_s(self):
        """languages.md: on by default for an expansion, off for validation."""
        self.assertTrue(Languages.parse('de', wildcard=True).wildcard)
        self.assertFalse(Languages.parse('de', wildcard=False).wildcard)

    def test_an_explicit_wildcard_turns_it_on_or_off(self):
        self.assertTrue(Languages.parse('de,*').wildcard)
        self.assertFalse(Languages.parse('de,*;q=0', wildcard=True).wildcard)
        self.assertEqual(Languages.parse('de,*;q=0').codes(), ['de'])
        self.assertTrue(Languages.parse('en,it,*').wildcard)

    def test_by_weight_then_as_given(self):
        self.assertEqual(Languages.parse('en, en-AU; q=0.4').codes(), ['en', 'en-AU'])
        self.assertEqual(Languages.parse('en;q=0.2, de;q=0.9, fr').codes(), ['fr', 'de', 'en'])
        self.assertEqual(Languages.parse('de,it,zh').codes(), ['de', 'it', 'zh'])

    def test_a_weight_of_zero_rules_a_language_out(self):
        self.assertEqual(Languages.parse('de, en;q=0').codes(), ['de'])

    def test_invalid(self):
        for value in ('-', 'de;q=2', 'de;q=x', 'de,,', '12', 'de-'):
            with self.subTest(value):
                with self.assertRaises(LanguageError) as raised:
                    Languages.parse(value)
                self.assertEqual(raised.exception.value, value)

    def test_spaces_and_case(self):
        self.assertEqual(Languages.parse(' de-ch ;q=0.5 , EN ').codes(), ['EN', 'de-ch'])


class MatchingTest(unittest.TestCase):
    def test_a_language_takes_its_own_tag_and_longer_ones(self):
        german = Language('de', 1.0)
        self.assertTrue(german.matches('de'))
        self.assertTrue(german.matches('de-CH'))
        self.assertTrue(german.matches('DE-ch'))
        self.assertFalse(german.matches('den'))
        self.assertFalse(german.matches('en'))
        self.assertFalse(german.matches(None))
        self.assertFalse(Language('de-CH', 1.0).matches('de'))
        self.assertTrue(Language('*', 1.0).matches('es'))

    def test_the_best_of_some_tags(self):
        languages = Languages.parse('de,en')
        self.assertEqual(languages.best(['en', 'de-CH', 'es']), 'de-CH')
        self.assertEqual(languages.best(['es', 'en']), 'en')
        self.assertIsNone(languages.best(['es']))
        self.assertIsNone(languages.best([]))

    def test_the_wildcard_never_chooses(self):
        """A wildcard says a display in another language is acceptable, not which: that's the caller's default."""
        self.assertIsNone(Languages.parse('de,*').best(['es']))

    def test_a_language_ruled_out_stays_out_whatever_the_wildcard(self):
        languages = Languages.parse('de;q=1,en;q=0,*;q=0.1')
        self.assertEqual((languages.codes(), languages.wildcard), (['de'], True))
        self.assertFalse(languages.takes('en'))
        self.assertFalse(languages.takes('en-GB'))
        self.assertTrue(languages.takes('fr'))

    def test_whether_a_tag_is_asked_for(self):
        languages = Languages.parse('de,*;q=0')
        self.assertTrue(languages.takes('de-CH'))
        self.assertFalse(languages.takes('en'))
        self.assertTrue(Languages.parse('de,*').takes('en'))


class TagTest(unittest.TestCase):
    def test_well_formed_tags(self):
        for tag in ('en', 'de-CH', 'zh-Hant-TW', 'sr-Latn', 'es-419', 'zxx', 'x-private', 'en-US-x-twain',
                    'sl-rozaj-biske', 'i-klingon', 'en-a-bbb-x-a-ccc'):
            with self.subTest(tag):
                self.assertTrue(is_valid_tag(tag))

    def test_ill_formed_tags(self):
        for tag in ('-', '', 'e', 'abcdefghi', 'de--CH', 'de-', '12', 'en_US', None):
            with self.subTest(tag):
                self.assertFalse(is_valid_tag(tag))


if __name__ == '__main__':
    unittest.main()
