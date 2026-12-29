"""
Tests for version strings (core.fhir.engine.versions): which versions a version or a wildcard names, as the HL7
Terminology Ecosystem IG's version cases use them (1.x.x, 1.0.x, an exact version; 1 is not a wildcard), and which of
several versions is the newest, by the resource's versionAlgorithm (semver per semver.org, integer, date, alpha,
natural).
"""
import unittest

from core.fhir.engine.versions import algorithm_of, compare, is_wildcard, matches, newest, pick


class MatchesTest(unittest.TestCase):
    def test_no_version_names_every_version(self):
        self.assertTrue(matches(None, '1.0.0'))
        self.assertTrue(matches('', None))

    def test_an_exact_version(self):
        self.assertTrue(matches('1.0.0', '1.0.0'))
        self.assertFalse(matches('1.0.0', '1.2.0'))
        self.assertFalse(matches('1.0.0', None))

    def test_a_wildcard_segment_matches_anything_there(self):
        for spec, version, expected in (('1.x.x', '1.0.0', True), ('1.x.x', '1.2.0', True), ('1.x.x', '2.4.0', False),
                                        ('1.0.x', '1.0.0', True), ('1.0.x', '1.2.0', False), ('1.X.X', '1.2.0', True),
                                        ('1.*', '1.2.0', True), ('1.x', '1.2.0', True), ('*', '2.4.0', True),
                                        ('1.0.x', '1.0', True), ('1.0.x', '1.0.1-draft', True)):
            with self.subTest(f'{spec} {version}'):
                self.assertEqual(matches(spec, version), expected)

    def test_a_partial_version_is_not_a_wildcard(self):
        """The IG's version-w-bad cases: an include of version 1 doesn't select 1.0.0 or 1.2.0."""
        self.assertFalse(matches('1', '1.0.0'))
        self.assertFalse(matches('1.0', '1.0.0'))

    def test_is_wildcard(self):
        self.assertTrue(is_wildcard('1.x.x'))
        self.assertTrue(is_wildcard('*'))
        self.assertFalse(is_wildcard('1'))
        self.assertFalse(is_wildcard('1.0.0'))
        self.assertFalse(is_wildcard(None))
        self.assertFalse(is_wildcard('2.x-alpha'))  # x only as a whole segment


class CompareTest(unittest.TestCase):
    def test_semver_orders_by_number_not_text(self):
        self.assertLess(compare('1.2.0', '1.10.0', 'semver'), 0)
        self.assertGreater(compare('2.0.0', '1.99.99', 'semver'), 0)
        self.assertEqual(compare('1.0.0', '1.0.0', 'semver'), 0)

    def test_semver_pre_releases_come_before_the_release(self):
        """semver.org 11: 1.0.0-alpha < 1.0.0-alpha.1 < 1.0.0-alpha.beta < 1.0.0-beta < 1.0.0-beta.2 <
        1.0.0-beta.11 < 1.0.0-rc.1 < 1.0.0; build metadata doesn't count."""
        ordered = ['1.0.0-alpha', '1.0.0-alpha.1', '1.0.0-alpha.beta', '1.0.0-beta', '1.0.0-beta.2', '1.0.0-beta.11',
                   '1.0.0-rc.1', '1.0.0']
        for lower, higher in zip(ordered, ordered[1:]):
            with self.subTest(f'{lower} < {higher}'):
                self.assertLess(compare(lower, higher, 'semver'), 0)
                self.assertGreater(compare(higher, lower, 'semver'), 0)
        self.assertEqual(compare('1.0.0+build.1', '1.0.0+build.2', 'semver'), 0)

    def test_integer_date_alpha_and_natural(self):
        self.assertLess(compare('9', '10', 'integer'), 0)
        self.assertLess(compare('2023-04-01', '2024-01', 'date'), 0)
        self.assertLess(compare('10', '9', 'alpha'), 0)
        self.assertLess(compare('2.9a', '2.10a', 'natural'), 0)
        self.assertLess(compare('v2', 'v10', 'natural'), 0)

    def test_without_an_algorithm_semver_when_both_parse_else_natural(self):
        self.assertLess(compare('1.2.0', '1.10.0'), 0)
        self.assertLess(compare('1.0.0-draft', '1.0.0'), 0)
        self.assertLess(compare('2.70', '2.81'), 0)
        self.assertLess(compare('20230301', '20240901'), 0)

    def test_an_algorithm_it_cannot_apply_falls_back_to_natural(self):
        self.assertLess(compare('abc', 'abd', 'integer'), 0)
        self.assertLess(compare('1.2', '1.10', 'semver'), 0)

    def test_any_number_of_digits(self):
        """More digits than int() reads (4,300), in every algorithm that reads numbers."""
        long, longer = '9' * 5000, '1' + '0' * 5000
        for algorithm, lower, higher in (
                ('integer', long, longer), ('integer', f'-{longer}', f'-{long}'), ('natural', f'v{long}', f'v{longer}'),
                ('semver', f'1.{long}.0', f'1.{longer}.0'), ('semver', f'1.0.0-{long}', f'1.0.0-{longer}'),
                (None, long, longer), (None, '1.0', long), ('natural', '7', '00' + long)):
            with self.subTest(f'{algorithm} {lower[:6]} {higher[:6]}'):
                self.assertLess(compare(lower, higher, algorithm), 0)
                self.assertGreater(compare(higher, lower, algorithm), 0)
        self.assertEqual(compare('007', '7', 'natural'), 0)

    def test_a_digit_that_is_not_0_to_9_is_text(self):
        for odd in ('²', '٣', '1.²', '٣.0.0', '1.0.0-²'):
            for algorithm in (None, 'semver', 'integer', 'date', 'natural'):
                with self.subTest(f'{algorithm} {odd}'):
                    self.assertEqual(compare(odd, '1.0', algorithm), -compare('1.0', odd, algorithm))
                    self.assertIn(newest([odd, '1.0'], algorithm), (odd, '1.0'))


class NewestAndPickTest(unittest.TestCase):
    def test_newest(self):
        self.assertEqual(newest(['1.0.0', '1.2.0', '1.10.0']), '1.10.0')
        self.assertEqual(newest(['1.0.0', None, '0.1.0']), '1.0.0')
        self.assertIsNone(newest([]))
        self.assertEqual(newest(['9', '10'], 'alpha'), '9')

    def test_pick_the_newest_that_matches(self):
        known = ['1.0.0', '1.2.0', '2.4.0']
        self.assertEqual(pick('1.x.x', known), '1.2.0')
        self.assertEqual(pick('1.0.x', known), '1.0.0')
        self.assertEqual(pick(None, known), '2.4.0')
        self.assertEqual(pick('2.4.0', known), '2.4.0')
        self.assertIsNone(pick('1', known))


class AlgorithmOfTest(unittest.TestCase):
    def test_from_a_string_or_a_coding(self):
        self.assertEqual(algorithm_of({'versionAlgorithmString': 'semver'}), 'semver')
        self.assertEqual(algorithm_of({'versionAlgorithmCoding': {
            'system': 'http://hl7.org/fhir/version-algorithm', 'code': 'semver'}}), 'semver')
        self.assertIsNone(algorithm_of({'version': '1.0.0'}))
        self.assertIsNone(algorithm_of(None))


if __name__ == '__main__':
    unittest.main()
